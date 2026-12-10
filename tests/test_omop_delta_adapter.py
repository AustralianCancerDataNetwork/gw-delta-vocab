"""Intake and integrity checks for OMOP vocabulary table files."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Drug_Strength,
)

from gw_delta_vocab.adapters.base import LayoutNotRecognised
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.model import Severity
from support.bundle_builder import write_bundle


def test_example_release_counts_match_the_manifest(example_bundle) -> None:
    concepts = example_bundle.concept
    assert example_bundle.source.findings == ()
    assert example_bundle.source.layout == "omop_delta"
    assert (len(example_bundle.vocabulary), len(example_bundle.concept_class)) == (1, 1)
    assert (len(concepts), len(example_bundle.relationship)) == (9, 2)
    assert len(example_bundle.concept_relationship) == 12
    assert example_bundle.concept_ancestor is None and example_bundle.concept_synonym is None
    assert sum(c.standard_concept == "S" for c in concepts) == 3
    assert [c.concept_id for c in concepts if c.standard_concept == "C"] == [2099100001]
    assert sum(c.invalid_reason == "D" for c in concepts) == 1
    assert sum(c.domain_id == "Metadata" for c in concepts) == 4
    assert min(c.concept_id for c in concepts) == 2099100001
    assert max(c.concept_id for c in concepts) == 2099100904


def test_columns_are_typed(example_bundle) -> None:
    root = next(c for c in example_bundle.concept if c.concept_id == 2099100001)
    assert isinstance(root, Concept)
    assert root.valid_start_date == date(2025, 1, 1)
    assert root.invalid_reason is None
    summary = next(r for r in example_bundle.relationship if r.relationship_id == "Summarizes sample")
    assert summary.is_ancestry_defining is False
    assert summary.reverse_relationship_id == "Sample summary in"


def test_metadata_files_become_provenance(example_bundle) -> None:
    kinds = [row.subject_type for row in example_bundle.provenance]
    assert (kinds.count("concept"), kinds.count("relationship")) == (1, 1)
    first = example_bundle.provenance[0]
    assert first.subject_key == (2099100003, "SAMPLE_OBSERVATION")
    assert first.confidence == 1.0 and first.reviewer_id is None


def test_bundle_hash_is_stable(example_bundle) -> None:
    again = OmopDeltaAdapter().load(example_bundle.source.path)
    assert again.source.bundle_sha256 == example_bundle.source.bundle_sha256
    assert "manifest.json" in example_bundle.source.file_sha256


def test_headers_match_case_insensitively(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    path = folder / "CONCEPT_delta.csv"
    lines = path.read_text().splitlines(keepends=True)
    path.write_text(lines[0].lower() + "".join(lines[1:]))
    bundle = OmopDeltaAdapter().load(folder)
    assert len(bundle.concept) == 3
    assert [f.code for f in bundle.source.findings] == ["CHECKSUM_MISMATCH"]


def _rewrite_header(folder: Path, file_name: str, old: str, new: str) -> None:
    path = folder / file_name
    text = path.read_text()
    path.write_text(text.replace(old, new, 1))


def test_extra_column_warns_and_missing_column_fails(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    _rewrite_header(folder, "VOCABULARY_delta.csv", "VOCABULARY_CONCEPT_ID", "VOCABULARY_CONCEPT_ID,NOTE")
    path = folder / "VOCABULARY_delta.csv"
    path.write_text(path.read_text().replace("2099000900\n", "2099000900,hello\n"))
    _rewrite_header(folder, "CONCEPT_delta.csv", "CONCEPT_CODE", "CODE")
    bundle = OmopDeltaAdapter().load(folder)

    found = {(f.code, f.severity) for f in bundle.source.findings}
    assert ("COLUMN_UNEXPECTED", Severity.WARNING) in found
    assert ("COLUMN_MISSING", Severity.ERROR) in found
    assert bundle.concept == ()
    assert len(bundle.vocabulary) == 1


def test_unparseable_values_are_findings(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    path = folder / "CONCEPT_delta.csv"
    path.write_text(path.read_text().replace("2099000002,Test score two,Observation,TST,Survey,S", "2099000002,Test score two,Observation,TST,Survey,X"))
    bundle = OmopDeltaAdapter().load(folder)
    parse = [f for f in bundle.source.findings if f.code == "ROW_UNPARSEABLE"]
    assert len(parse) == 1 and parse[0].key == "CONCEPT_delta.csv:3"
    assert len(bundle.concept) == 2


def test_missing_listed_file_is_an_error(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    (folder / "RELATIONSHIP_delta.csv").unlink()
    bundle = OmopDeltaAdapter().load(folder)
    assert [f.code for f in bundle.source.findings] == ["FILE_MISSING"]


def test_accepts_a_checksum_manifest_without_release_metadata(tmp_path: Path) -> None:
    folder = write_bundle(
        tmp_path / "delta",
        manifest_fields={"vocabulary_id": None, "release": None, "load_order": None},
    )

    assert OmopDeltaAdapter().load(folder).source.findings == ()


def test_preserves_optional_omop_tables_without_a_concept_file(tmp_path: Path) -> None:
    (tmp_path / "DRUG_STRENGTH_delta.csv").write_text(
        "DRUG_CONCEPT_ID,INGREDIENT_CONCEPT_ID,AMOUNT_VALUE,AMOUNT_UNIT_CONCEPT_ID,"
        "NUMERATOR_VALUE,NUMERATOR_UNIT_CONCEPT_ID,DENOMINATOR_VALUE,DENOMINATOR_UNIT_CONCEPT_ID,"
        "BOX_SIZE,VALID_START_DATE,VALID_END_DATE,INVALID_REASON\n"
        "100,200,5.5,300,,,,,,2025-01-01,2099-12-31,\n"
    )

    bundle = OmopDeltaAdapter().load(tmp_path)

    assert bundle.source.findings == ()
    assert bundle.concept == ()
    strength, = bundle.drug_strength
    assert isinstance(strength, Drug_Strength)
    assert (strength.amount_value, strength.amount_unit_concept_id) == (5.5, 300)


def test_source_to_concept_map_is_rejected_until_omop_alchemy_fixes_its_schema(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "delta")
    (folder / "source_to_concept_map.csv").write_text(
        "source_code,source_concept_id,source_vocabulary_id,source_code_description,"
        "target_concept_id,target_vocabulary_id,valid_start_date,valid_end_date,invalid_reason\n"
        "LOCAL,0,LOCAL,Local code,100,HOST,2025-01-01,2099-12-31,\n"
    )

    bundle = OmopDeltaAdapter().load(folder)

    finding, = (f for f in bundle.source.findings if f.code == "TABLE_UNSUPPORTED")
    assert finding.severity is Severity.ERROR
    assert finding.key == "source_to_concept_map.csv"
    assert "Maps to" in finding.message
    assert not hasattr(bundle, "source_to_concept_map")


def test_version_patch_operations_are_not_read_as_table_rows(tmp_path: Path) -> None:
    (tmp_path / "CONCEPT.csv").write_text("row_change_type,attribute_modified,concept_id\nD,,1\n")

    bundle = OmopDeltaAdapter().load(tmp_path)

    assert bundle.concept == ()
    assert [f.code for f in bundle.source.findings] == ["PATCH_FORMAT_UNSUPPORTED"]


def test_load_order_file_removed_with_its_entry_is_an_error(tmp_path: Path) -> None:
    folder = write_bundle(
        tmp_path / "b", manifest_patch={"CONCEPT_RELATIONSHIP_delta.csv": None}
    )
    (folder / "CONCEPT_RELATIONSHIP_delta.csv").unlink()
    bundle = OmopDeltaAdapter().load(folder)
    assert [(f.code, f.key) for f in bundle.source.findings] == [
        ("FILE_MISSING", "CONCEPT_RELATIONSHIP_delta.csv")
    ]


def test_load_order_file_without_checksum_is_an_error(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    (folder / "EXTRA_delta.csv").write_text("A\n1\n", encoding="utf-8")
    manifest_path = folder / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["load_order"].append("EXTRA_delta.csv")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    bundle = OmopDeltaAdapter().load(folder)
    assert [(f.code, f.key) for f in bundle.source.findings] == [
        ("FILE_UNLISTED", "EXTRA_delta.csv")
    ]


@pytest.mark.parametrize("load_order", [None, [], "CONCEPT_delta.csv", [1]])
def test_manifest_needs_a_load_order(tmp_path: Path, load_order) -> None:
    folder = write_bundle(tmp_path / "b", manifest_fields={"load_order": load_order})
    bundle = OmopDeltaAdapter().load(folder)
    assert [(f.code, f.key) for f in bundle.source.findings] == [("LOAD_ORDER_INVALID", "load_order")]


def test_other_layouts_are_refused(tmp_path: Path) -> None:
    assert not OmopDeltaAdapter().detect(tmp_path)
    with pytest.raises(LayoutNotRecognised):
        OmopDeltaAdapter().load(tmp_path)


@pytest.mark.parametrize(("filename", "edit", "code"), [
    ("manifest.json", lambda _: "{", "MANIFEST_INVALID"),
    ("CONCEPT_delta.csv", lambda text: text.replace("CONCEPT_NAME", "CONCEPT_ID", 1), "COLUMN_DUPLICATE"),
])
def test_malformed_release_artifacts(tmp_path, filename, edit, code):
    folder = write_bundle(tmp_path / "b")
    sample = folder / filename
    sample.write_text(edit(sample.read_text()))
    assert code in {row.code for row in OmopDeltaAdapter().load(folder).source.findings}


def test_alternate_names_for_same_table_are_ambiguous(tmp_path):
    folder = write_bundle(tmp_path / "b")
    (folder / "concept.csv").write_bytes((folder / "CONCEPT_delta.csv").read_bytes())
    assert "FILE_AMBIGUOUS" in {row.code for row in OmopDeltaAdapter().load(folder).source.findings}
