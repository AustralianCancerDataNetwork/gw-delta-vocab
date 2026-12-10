"""Synthetic bundles that each trigger exactly one error code."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.descriptor import parse_descriptor
from gw_delta_vocab.model import Severity
from gw_delta_vocab.reserved import ReservedBlock
from gw_delta_vocab.validate import ValidationReport, validate
from support.bundle_builder import (
    BASE_DESCRIPTOR,
    base_tables,
    concept,
    edge,
    write_bundle,
)
from support.host import FINDING, HOST_VOCABULARY, SCORE, VOCABULARY_METADATA

Tables = dict[str, list[list[Any]]]


def _metadata(concept_id: int, kind: str) -> list[Any]:
    return concept(
        concept_id, f"{kind} metadata", vocabulary=kind, concept_class=kind, domain="Metadata", standard=""
    )


def _add(file_name: str, *rows: list[Any]) -> Callable[[Tables], None]:
    def mutate(tables: Tables) -> None:
        tables[file_name].extend(rows)

    return mutate


def _drop_inverse(tables: Tables) -> None:
    tables["CONCEPT_RELATIONSHIP_delta.csv"].pop()


def _classification_maps_to(tables: Tables) -> None:
    tables["CONCEPT_delta.csv"][1][5] = "C"
    tables["CONCEPT_RELATIONSHIP_delta.csv"] = [
        row for row in tables["CONCEPT_RELATIONSHIP_delta.csv"] if row[:2] != [2099000002, 2099000002]
    ]
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [
        edge(2099000002, 2099000001, "Maps to"),
        edge(2099000001, 2099000002, "Mapped from"),
    ]


def _duplicate_concept(tables: Tables) -> None:
    tables["CONCEPT_delta.csv"].append(list(tables["CONCEPT_delta.csv"][0]))


def _deprecate_last_inverse(tables: Tables) -> None:
    tables["CONCEPT_RELATIONSHIP_delta.csv"][-1][5] = "D"


def _rename_concept(tables: Tables) -> None:
    tables["CONCEPT_delta.csv"][0][1] = "Edited after release"


CASES: dict[str, tuple[Callable[[Tables], None] | None, dict[str, dict[str, Any] | None], str]] = {
    "checksum": (None, {"CONCEPT_delta.csv": {"sha256": "0" * 64}}, "CHECKSUM_MISMATCH"),
    "rowcount": (None, {"CONCEPT_delta.csv": {"rows": 99}}, "ROW_COUNT_MISMATCH"),
    "below-floor": (_add("CONCEPT_delta.csv", concept(1_999_999_999, "Below the floor")), {}, "ID_BELOW_CUSTOM_FLOOR"),
    "outside-declared-range": (
        _add("CONCEPT_delta.csv", concept(2099001000, "Outside the range")),
        {},
        "ID_OUTSIDE_RANGE",
    ),
    "vocabulary-collision": (
        lambda t: (
            _add("VOCABULARY_delta.csv", [HOST_VOCABULARY, "Existing host namespace", "", "1.0", 2099000901])(t),
            _add("CONCEPT_delta.csv", _metadata(2099000901, "Vocabulary"))(t),
        ),
        {},
        "NAMESPACE_TAKEN",
    ),
    "missing-inverse": (_drop_inverse, {}, "RELATIONSHIP_INVERSE_MISSING"),
    "deprecated-inverse-of-active-edge": (_deprecate_last_inverse, {}, "RELATIONSHIP_INVERSE_MISSING"),
    "unlisted-file": (_rename_concept, {"CONCEPT_delta.csv": None}, "FILE_UNLISTED"),
    "unknown-synonym-language": (
        lambda t: t.update({"CONCEPT_SYNONYM_delta.csv": [[2099000001, "Score one", 999]]}),
        {},
        "REFERENCE_MISSING",
    ),
    "unknown-relationship": (
        _add("CONCEPT_RELATIONSHIP_delta.csv", edge(2099000001, 2099000002, "Frobnicates")),
        {},
        "RELATIONSHIP_UNKNOWN",
    ),
    "duplicate-concept": (_duplicate_concept, {}, "DUPLICATE_KEY"),
    "classification-maps-to": (_classification_maps_to, {}, "CLASSIFICATION_HAS_MAPS_TO"),
    "deprecated-standard": (
        _add("CONCEPT_delta.csv", concept(2099000003, "Retired", invalid="D")),
        {},
        "DEPRECATED_CONCEPT_FLAGGED",
    ),
    "unknown-reference": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(2099000001, 999, "Has property"),
            edge(999, 2099000001, "Property of"),
        ),
        {},
        "REFERENCE_MISSING",
    ),
    "override-host-concept": (
        _add("CONCEPT_delta.csv", concept(SCORE, "Score, renamed", vocabulary=HOST_VOCABULARY, standard="")),
        {},
        "OVERRIDE_UNSUPPORTED",
    ),
    "override-foreign-relationship": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(SCORE, FINDING, "Concept replaced by"),
            edge(FINDING, SCORE, "Concept replaces"),
        ),
        {},
        "OVERRIDE_NOT_ALLOWED",
    ),
    "override-foreign-deprecation": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(SCORE, FINDING, "Concept replaced by", invalid="D"),
            edge(FINDING, SCORE, "Concept replaces", invalid="D"),
        ),
        {},
        "OVERRIDE_UNSUPPORTED",
    ),
    "override-ancestry": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(2099000001, FINDING, "Subsumes"),
            edge(FINDING, 2099000001, "Is a"),
        ),
        {},
        "OVERRIDE_NOT_ALLOWED",
    ),
    "override-metadata": (
        _add("VOCABULARY_delta.csv", ["None", "Host metadata", "", "1.0", VOCABULARY_METADATA]),
        {},
        "OVERRIDE_UNSUPPORTED",
    ),
}


def _validate(
    tmp_path: Path,
    mutate,
    patch,
    descriptor_text: str = BASE_DESCRIPTOR,
    host=None,
    manifest_fields: dict[str, Any] | None = None,
):
    tables = base_tables()
    if mutate is not None:
        mutate(tables)
    folder = write_bundle(
        tmp_path / "bundle", tables, manifest_patch=patch, manifest_fields=manifest_fields
    )
    bundle = OmopDeltaAdapter().load(folder)
    return validate(bundle, parse_descriptor(descriptor_text).descriptor, host)


def _error_codes(report: ValidationReport) -> set[str]:
    return {f.code for f in report.findings if f.severity is Severity.ERROR}


def test_base_bundle_is_valid(tmp_path: Path, host) -> None:
    report = _validate(tmp_path, None, {}, host=host)
    assert _error_codes(report) == set()
    assert dict(report.codes(Severity.WARNING)) == {}
    assert report.codes(Severity.INFO)["REFERENCES_CHECKED"] == 1
    assert report.codes(Severity.INFO)["METADATA_CONCEPT_OWNED"] == 1


@pytest.mark.parametrize("case", sorted(CASES))
def test_fixture_triggers_exactly_its_code(tmp_path: Path, host, case: str) -> None:
    mutate, patch, expected = CASES[case]
    report = _validate(tmp_path, mutate, patch, host=host)
    assert _error_codes(report) == {expected}
    assert report.exit_code == 1


def test_an_allowed_override_is_reported_but_not_an_error(tmp_path: Path, host) -> None:
    mutate, patch, _ = CASES["override-foreign-relationship"]
    allowing = BASE_DESCRIPTOR + '\n[overrides]\nallow = ["relationship_add_foreign"]\n'
    report = _validate(tmp_path, mutate, patch, allowing, host=host)
    assert report.ok
    assert report.codes(Severity.INFO)["OVERRIDE_DECLARED"] == 2


def test_reserved_block_without_takeover_warns(tmp_path: Path, host) -> None:
    block = ReservedBlock("Fixture reserved block", 2099000000, 2099001000)
    bundle = OmopDeltaAdapter().load(write_bundle(tmp_path / "bundle"))
    report = validate(bundle, parse_descriptor(BASE_DESCRIPTOR).descriptor, host, reserved_ranges=(block,))
    reserved = [f for f in report.findings if f.code == "ID_RANGE_RESERVED"]
    assert [(f.severity, f.key) for f in reserved] == [(Severity.WARNING, block.name)]


@pytest.mark.parametrize(
    ("change", "key"),
    [
        (('version = "1.0"', 'version = "9.9"'), "release=1.0"),
        (('vocabulary_ids = ["TST"]', 'vocabulary_ids = ["TST", "OTHER"]'), None),
    ],
)
def test_descriptor_must_describe_the_release(tmp_path: Path, host, change, key) -> None:
    report = _validate(tmp_path, None, {}, BASE_DESCRIPTOR.replace(*change), host=host)
    identity = [f for f in report.findings if f.code == "RELEASE_ID_MISMATCH"]
    if key is None:
        assert identity == []
    else:
        assert _error_codes(report) == {"RELEASE_ID_MISMATCH"}
        assert {f.key for f in identity} == {key, "TST"}


def test_release_vocabulary_must_be_declared(tmp_path: Path, host) -> None:
    report = _validate(tmp_path, None, {}, host=host, manifest_fields={"vocabulary_id": "XYZ"})
    identity = {f.key for f in report.findings if f.code == "RELEASE_ID_MISMATCH"}
    assert identity == {"vocabulary_id=XYZ"}


@pytest.mark.parametrize("dropped", ["release", "vocabulary_id"])
@pytest.mark.parametrize("descriptor_version", ["1.0", "9.9"])
def test_release_identity_must_be_verifiable(
    tmp_path: Path, host, dropped: str, descriptor_version: str
) -> None:
    descriptor = BASE_DESCRIPTOR.replace('version = "1.0"', f'version = "{descriptor_version}"')
    report = _validate(
        tmp_path, None, {}, descriptor, host=host, manifest_fields={dropped: None}
    )
    assert not report.ok
    assert _error_codes(report) == {"RELEASE_ID_MISMATCH"}


def test_replaced_concept_requires_updated_flag_and_successor_mapping(tmp_path, host):
    from support.host import HOST_CHILD

    def replaced(tables):
        tables["CONCEPT_delta.csv"].append(concept(2099000003, "Deprecated answer", standard="", invalid="D"))
        tables["CONCEPT_RELATIONSHIP_delta.csv"].extend((
            edge(2099000003, HOST_CHILD, "Concept replaced by"),
            edge(HOST_CHILD, 2099000003, "Concept replaces"),
        ))

    report = _validate(tmp_path, replaced, {}, host=host)
    assert report.ok
    assert report.codes(Severity.WARNING) == {
        "REPLACED_CONCEPT_FLAG_INVALID": 1, "REPLACED_CONCEPT_NOT_MAPPED": 1,
    }


def _mutate_content_rule(name, tables):
    first, second, new = 2099000001, 2099000002, 2099000003
    contents = tables["CONCEPT_delta.csv"]
    relationships = tables["CONCEPT_RELATIONSHIP_delta.csv"]
    if name == "duplicate-code":
        contents[1][6] = contents[0][6]
    elif name == "host-vocabulary":
        contents[0][3] = HOST_VOCABULARY
    elif name == "invalid-domain":
        contents[0][2] = "Unregistered domain"
    elif name == "metadata-shape":
        tables["VOCABULARY_delta.csv"][0][-1] = first
    elif name == "nonstandard-target":
        contents.append(concept(new, "Source", standard=""))
        relationships.extend((edge(new, SCORE, "Maps to"), edge(SCORE, new, "Mapped from")))
    elif name == "standard-elsewhere":
        relationships.extend((edge(first, second, "Maps to"), edge(second, first, "Mapped from")))
    elif name == "usage-lint":
        contents[0][4] = "Person"
    elif name == "invalid-reference":
        from support.host import RETIRED

        relationships.extend((edge(first, RETIRED, "Has property"), edge(RETIRED, first, "Property of")))
    elif name == "invalid-ancestor-levels":
        tables["CONCEPT_ANCESTOR_delta.csv"] = [[first, second, 4, 1]]
    elif name == "dropped-edge":
        contents.append(concept(new, "Parent", standard=""))
        relationships.extend((edge(new, first, "Subsumes"), edge(first, new, "Is a")))


@pytest.mark.parametrize(("name", "expected"), [
    ("duplicate-code", "DUPLICATE_CONCEPT_CODE"),
    ("host-vocabulary", "CUSTOM_CONCEPT_HOST_VOCABULARY"),
    ("invalid-domain", "NAMESPACE_UNKNOWN"),
    ("metadata-shape", "METADATA_CONCEPT_SHAPE"),
    ("nonstandard-target", "MAPS_TO_TARGET_NOT_STANDARD"),
    ("standard-elsewhere", "STANDARD_MAPS_ELSEWHERE"),
    ("usage-lint", "RELATIONSHIP_USAGE_DIVERGES"),
    ("invalid-reference", "REFERENCE_INVALID"),
    ("invalid-ancestor-levels", "ANCESTRY_LEVELS_INVALID"),
    ("dropped-edge", "ANCESTRY_EDGE_DROPPED"),
])
def test_content_rules(tmp_path, host, name, expected):
    assert _validate(tmp_path, partial(_mutate_content_rule, name), {}, host=host).codes()[expected] >= 1


@pytest.mark.parametrize(("extra", "code"), [
    ('[hierarchy]\nexclude = ["unknown"]\n', "ANCESTRY_EXCLUDE_UNKNOWN"),
    ('[hierarchy]\nextra = ["Maps to"]\n', "ANCESTRY_RELATIONSHIP_INVALID"),
    ('[overrides]\nallow = ["ancestry"]\n', "OVERRIDE_UNUSED"),
    ('[relationship_classes]\n"Is a" = { kind = "Hierarchy", subkind = "Categorical", direction = "up" }\n',
     "RELATIONSHIP_CLASSIFICATION_INVALID"),
    ('[relationship_semantics]\n"Has component" = { meaning = "part", closure = true, direction = "down" }\n'
     '"Component of" = { meaning = "part", closure = true, direction = "up" }\n',
     "STRUCTURE_RELATIONSHIP_INVALID"),
])
def test_descriptor_content_rules(tmp_path, host, extra, code):
    report = _validate(tmp_path, None, {}, BASE_DESCRIPTOR + "\n" + extra, host=host)
    assert report.codes()[code] == 1


def test_competing_supersession_targets(tmp_path, host):
    from support.host import HOST_CHILD

    def mutate(tables):
        for target in (2099000001, 2099000002):
            tables["CONCEPT_RELATIONSHIP_delta.csv"].extend((
                edge(HOST_CHILD, target, "Maps to"), edge(target, HOST_CHILD, "Mapped from"),
            ))

    report = _validate(
        tmp_path, mutate, {}, BASE_DESCRIPTOR + '\n[supersedes]\nconcept_ids = [702]\n', host=host,
    )
    assert _error_codes(report) == {"SUPERSESSION_CROSSWALK_AMBIGUOUS"}
