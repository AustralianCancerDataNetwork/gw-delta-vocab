"""Synthetic bundles that each trigger exactly one error code."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bundle_builder import (
    BASE_DESCRIPTOR,
    FINDING,
    SCORE,
    base_tables,
    concept,
    edge,
    write_bundle,
)
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.descriptor import parse_descriptor
from gw_delta_vocab.model import Severity
from gw_delta_vocab.validate import ValidationReport, validate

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
    "checksum": (None, {"CONCEPT_delta.csv": {"sha256": "0" * 64}}, "A-CHECKSUM"),
    "rowcount": (None, {"CONCEPT_delta.csv": {"rows": 99}}, "A-ROWCOUNT"),
    "below-floor": (_add("CONCEPT_delta.csv", concept(1_999_999_999, "Below the floor")), {}, "B-RANGE-FLOOR"),
    "outside-declared-range": (
        _add("CONCEPT_delta.csv", concept(2099001000, "Outside the range")),
        {},
        "B-RANGE-DECL",
    ),
    "vocabulary-collision": (
        lambda t: (
            _add("VOCABULARY_delta.csv", ["LOINC", "Not LOINC", "", "", 2099000901])(t),
            _add("CONCEPT_delta.csv", _metadata(2099000901, "Vocabulary"))(t),
        ),
        {},
        "B-NS-VOCAB",
    ),
    "undeclared-class": (
        lambda t: (
            _add("CONCEPT_CLASS_delta.csv", ["TST Thing", "TST Thing", 2099000901])(t),
            _add("CONCEPT_delta.csv", _metadata(2099000901, "Concept Class"))(t),
        ),
        {},
        "B-NS-UNDECLARED",
    ),
    "missing-inverse": (_drop_inverse, {}, "B-REL-INVERSE"),
    "deprecated-inverse-of-active-edge": (_deprecate_last_inverse, {}, "B-REL-INVERSE"),
    "unlisted-file": (_rename_concept, {"CONCEPT_delta.csv": None}, "A-UNLISTED"),
    "unknown-synonym-language": (
        lambda t: t.update({"CONCEPT_SYNONYM_delta.csv": [[2099000001, "Score one", 999]]}),
        {},
        "B-REF-MISSING",
    ),
    "unknown-relationship": (
        _add("CONCEPT_RELATIONSHIP_delta.csv", edge(2099000001, 2099000002, "Frobnicates")),
        {},
        "B-REL-UNKNOWN",
    ),
    "duplicate-concept": (_duplicate_concept, {}, "B-DUP"),
    "classification-maps-to": (_classification_maps_to, {}, "B-FLAG-C-MAPS"),
    "deprecated-standard": (
        _add("CONCEPT_delta.csv", concept(2099000003, "Retired", invalid="D")),
        {},
        "B-FLAG-DEPRECATED",
    ),
    "unknown-reference": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(2099000001, 999, "Has property"),
            edge(999, 2099000001, "Property of"),
        ),
        {},
        "B-REF-MISSING",
    ),
    "override-host-concept": (
        _add("CONCEPT_delta.csv", concept(SCORE, "Score, renamed", vocabulary="LOINC", standard="")),
        {},
        "J-OVERRIDE-concept_attr",
    ),
    "override-foreign-relationship": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(SCORE, FINDING, "Concept replaced by"),
            edge(FINDING, SCORE, "Concept replaces"),
        ),
        {},
        "J-OVERRIDE-relationship_add_foreign",
    ),
    "override-foreign-deprecation": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(SCORE, FINDING, "Concept replaced by", invalid="D"),
            edge(FINDING, SCORE, "Concept replaces", invalid="D"),
        ),
        {},
        "J-OVERRIDE-relationship_deprecate",
    ),
    "override-ancestry": (
        _add(
            "CONCEPT_RELATIONSHIP_delta.csv",
            edge(2099000001, FINDING, "Subsumes"),
            edge(FINDING, 2099000001, "Is a"),
        ),
        {},
        "J-OVERRIDE-ancestry",
    ),
    "override-metadata": (
        _add("VOCABULARY_delta.csv", ["None", "OMOP Standardized Vocabularies", "", "TST", 44819096]),
        {},
        "J-OVERRIDE-metadata",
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
    assert dict(report.codes(Severity.WARN)) == {}


@pytest.mark.parametrize("case", sorted(CASES))
def test_fixture_triggers_exactly_its_code(tmp_path: Path, host, case: str) -> None:
    mutate, patch, expected = CASES[case]
    report = _validate(tmp_path, mutate, patch, host=host)
    assert _error_codes(report) == {expected}
    assert report.exit_code == 1


def test_an_allowed_override_is_reported_but_not_an_error(tmp_path: Path, host) -> None:
    mutate, patch, code = CASES["override-host-concept"]
    allowing = BASE_DESCRIPTOR + '\n[overrides]\nallow = ["concept_attr"]\n'
    report = _validate(tmp_path, mutate, patch, allowing, host=host)
    assert report.ok
    assert report.codes(Severity.INFO)[code] == 1


def test_reserved_block_without_takeover_warns(tmp_path: Path, host) -> None:
    inside_mimic = BASE_DESCRIPTOR.replace("2099000001, 2099000999", "2061500001, 2061500999")
    report = _validate(tmp_path, lambda t: None, {}, inside_mimic, host=host)
    reserved = [f for f in report.findings if f.code == "B-RANGE-RESERVED"]
    assert [(f.severity, f.key) for f in reserved] == [(Severity.WARN, "CVB MIMIC4")]


@pytest.mark.parametrize(
    ("change", "key"),
    [
        (('version = "1.0"', 'version = "9.9"'), "release=1.0"),
        (('vocabulary_ids = ["TST"]', 'vocabulary_ids = ["TST", "OTHER"]'), None),
    ],
)
def test_descriptor_must_describe_the_release(tmp_path: Path, host, change, key) -> None:
    report = _validate(tmp_path, None, {}, BASE_DESCRIPTOR.replace(*change), host=host)
    identity = [f for f in report.findings if f.code == "A-RELEASE-ID"]
    if key is None:
        assert identity == []
    else:
        assert _error_codes(report) == {"A-RELEASE-ID"}
        assert [f.key for f in identity] == [key]


def test_release_vocabulary_must_be_declared(tmp_path: Path, host) -> None:
    descriptor = BASE_DESCRIPTOR.replace('vocabulary_ids = ["TST"]', 'vocabulary_ids = ["XYZ"]')
    report = _validate(tmp_path, None, {}, descriptor, host=host)
    identity = {f.key for f in report.findings if f.code == "A-RELEASE-ID"}
    assert identity == {"vocabulary_id=TST"}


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
    assert _error_codes(report) == {"A-RELEASE-ID"}
