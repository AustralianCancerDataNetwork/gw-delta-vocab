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

from bundle_builder import write_bundle
from gw_delta_vocab.adapters.base import LayoutNotRecognised
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.model import Severity


def test_gbhi_release_counts_match_the_manifest(gbhi_bundle) -> None:
    concepts = gbhi_bundle.concept
    assert gbhi_bundle.source.findings == ()
    assert gbhi_bundle.source.layout == "omop_delta"
    assert (len(gbhi_bundle.vocabulary), len(gbhi_bundle.concept_class)) == (1, 3)
    assert (len(concepts), len(gbhi_bundle.relationship)) == (429, 2)
    assert len(gbhi_bundle.concept_relationship) == 4122
    assert gbhi_bundle.concept_ancestor is None and gbhi_bundle.concept_synonym is None
    assert sum(c.standard_concept == "S" for c in concepts) == 413
    assert [c.concept_id for c in concepts if c.standard_concept == "C"] == [2071500011]
    assert sum(c.invalid_reason == "D" for c in concepts) == 9
    assert sum(c.domain_id == "Metadata" for c in concepts) == 6
    assert min(c.concept_id for c in concepts) == 2071500001
    assert max(c.concept_id for c in concepts) == 2071500447


def test_columns_are_typed(gbhi_bundle) -> None:
    moca = next(c for c in gbhi_bundle.concept if c.concept_id == 2071500001)
    assert isinstance(moca, Concept)
    assert moca.valid_start_date == date(2025, 10, 23)
    assert moca.invalid_reason is None
    derived = next(r for r in gbhi_bundle.relationship if r.relationship_id == "Derived from")
    assert derived.is_ancestry_defining is False and derived.reverse_relationship_id == "Source of"


def test_metadata_files_become_provenance(gbhi_bundle) -> None:
    kinds = [row.subject_type for row in gbhi_bundle.provenance]
    assert (kinds.count("concept"), kinds.count("relationship")) == (429, 4122)
    first = gbhi_bundle.provenance[0]
    assert first.subject_key == (2071500001, "MOCA_PANEL")
    assert first.confidence == 1.0 and first.reviewer_id is None


def test_bundle_hash_is_stable(gbhi_bundle) -> None:
    again = OmopDeltaAdapter().load(gbhi_bundle.source.path)
    assert again.source.bundle_sha256 == gbhi_bundle.source.bundle_sha256
    assert "manifest.json" in gbhi_bundle.source.file_sha256


def test_headers_match_case_insensitively(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    path = folder / "CONCEPT_delta.csv"
    lines = path.read_text().splitlines(keepends=True)
    path.write_text(lines[0].lower() + "".join(lines[1:]))
    bundle = OmopDeltaAdapter().load(folder)
    assert len(bundle.concept) == 3
    assert [f.code for f in bundle.source.findings] == ["A-CHECKSUM"]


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
    assert ("A-COLUMN-EXTRA", Severity.WARN) in found
    assert ("A-COLUMN-MISSING", Severity.ERROR) in found
    assert bundle.concept == ()
    assert len(bundle.vocabulary) == 1


def test_unparseable_values_are_findings(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    path = folder / "CONCEPT_delta.csv"
    path.write_text(path.read_text().replace("2099000002,Test score two,Observation,TST,Survey,S", "2099000002,Test score two,Observation,TST,Survey,X"))
    bundle = OmopDeltaAdapter().load(folder)
    parse = [f for f in bundle.source.findings if f.code == "A-PARSE"]
    assert len(parse) == 1 and parse[0].key == "CONCEPT_delta.csv:3"
    assert len(bundle.concept) == 2


def test_missing_listed_file_is_an_error(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b")
    (folder / "RELATIONSHIP_delta.csv").unlink()
    bundle = OmopDeltaAdapter().load(folder)
    assert [f.code for f in bundle.source.findings] == ["A-FILE-MISSING"]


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
        "LOCAL,0,LOCAL,Local code,100,RxNorm,2025-01-01,2099-12-31,\n"
    )

    bundle = OmopDeltaAdapter().load(folder)

    finding, = (f for f in bundle.source.findings if f.code == "A-TABLE-UNSUPPORTED")
    assert finding.severity is Severity.ERROR
    assert finding.key == "source_to_concept_map.csv"
    assert "Maps to" in finding.message
    assert not hasattr(bundle, "source_to_concept_map")


def test_version_patch_operations_are_not_read_as_table_rows(tmp_path: Path) -> None:
    (tmp_path / "CONCEPT.csv").write_text("row_change_type,attribute_modified,concept_id\nD,,1\n")

    bundle = OmopDeltaAdapter().load(tmp_path)

    assert bundle.concept == ()
    assert [f.code for f in bundle.source.findings] == ["A-PATCH-FORMAT"]


def test_load_order_file_removed_with_its_entry_is_an_error(tmp_path: Path) -> None:
    folder = write_bundle(
        tmp_path / "b", manifest_patch={"CONCEPT_RELATIONSHIP_delta.csv": None}
    )
    (folder / "CONCEPT_RELATIONSHIP_delta.csv").unlink()
    bundle = OmopDeltaAdapter().load(folder)
    assert [(f.code, f.key) for f in bundle.source.findings] == [
        ("A-FILE-MISSING", "CONCEPT_RELATIONSHIP_delta.csv")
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
        ("A-UNLISTED", "EXTRA_delta.csv")
    ]


@pytest.mark.parametrize("load_order", [None, [], "CONCEPT_delta.csv", [1]])
def test_manifest_needs_a_load_order(tmp_path: Path, load_order) -> None:
    folder = write_bundle(tmp_path / "b", manifest_fields={"load_order": load_order})
    bundle = OmopDeltaAdapter().load(folder)
    assert [(f.code, f.key) for f in bundle.source.findings] == [("A-LOAD-ORDER", "load_order")]


def test_other_layouts_are_refused(tmp_path: Path) -> None:
    assert not OmopDeltaAdapter().detect(tmp_path)
    with pytest.raises(LayoutNotRecognised):
        OmopDeltaAdapter().load(tmp_path)
