"""GBHI 2.1 findings against the recorded datathon host."""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path
from typing import Any

import pytest

from conftest import GBHI_DESCRIPTOR, GBHI_RELEASE
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.descriptor import Descriptor
from gw_delta_vocab.model import Severity
from gw_delta_vocab.reserved import KnownLayer
from gw_delta_vocab.validate import validate


def _descriptor_without(*sections: str, takes_over: bool = True) -> Descriptor:
    data = tomllib.loads(GBHI_DESCRIPTOR.read_text(encoding="utf-8"))
    for section in sections:
        data.pop(section)
    if not takes_over:
        data["ids"].pop("takes_over_block")
    return Descriptor.model_validate(data)


def _codes(report, severity):
    return dict(report.codes(severity))


def test_gbhi_golden(gbhi_bundle, gbhi_descriptor, host) -> None:
    report = validate(gbhi_bundle, gbhi_descriptor.descriptor, host)

    assert report.ok, [f for f in report.findings if f.severity is Severity.ERROR]
    assert _codes(report, Severity.WARN) == {"B-LINT-ATTR-STANDARD": 15}
    assert _codes(report, Severity.INFO) == {
        "B-RANGE-RESERVED": 1,
        "B-META-OWN": 6,
        "B-EXT-COUNT": 1,
        "B-LINT-REL-USAGE": 1,
        "B-LINT-DUP-NAME": 1,
        "B-HOST-VERSION": 1,
    }
    by_code = {f.code: f for f in report.findings if f.severity is Severity.INFO}
    assert by_code["B-EXT-COUNT"].key == "14"
    assert by_code["B-LINT-REL-USAGE"].key == "Has component"
    assert by_code["B-LINT-DUP-NAME"].key == "2071500004~43054915"
    assert by_code["B-RANGE-RESERVED"].key == "CVB PSYCHIATRY"
    assert report.host_vocabulary_version == "v5.0 29-AUG-26"


def test_gbhi_methods_are_the_standard_attribute_targets(gbhi_bundle, gbhi_descriptor, host) -> None:
    report = validate(gbhi_bundle, gbhi_descriptor.descriptor, host)
    flagged = {int(f.key) for f in report.findings if f.code == "B-LINT-ATTR-STANDARD"}
    methods = {c.concept_id for c in gbhi_bundle.concept if c.concept_class_id == "GBHI Method"}
    assert flagged == methods


def test_report_is_deterministic(gbhi_bundle, gbhi_descriptor, host) -> None:
    first = validate(gbhi_bundle, gbhi_descriptor.descriptor, host)
    second = validate(gbhi_bundle, gbhi_descriptor.descriptor, host)
    assert first.as_dict() == second.as_dict()


def test_undeclared_supersession_and_relationship_usage_warn(gbhi_bundle, host) -> None:
    descriptor = _descriptor_without("supersedes", "relationship_semantics", takes_over=False)
    report = validate(gbhi_bundle, descriptor, host)

    assert report.ok
    # Undeclared, `Has component` reads as LOINC's attribute axis: its 200 standard GBHI
    # targets join the 15 Method concepts, because the host's Survey targets are parts.
    assert _codes(report, Severity.WARN) == {
        "B-LINT-ATTR-STANDARD": 215,
        "B-LINT-DUP-NAME": 1,
        "B-LINT-REL-USAGE": 1,
        "B-RANGE-RESERVED": 1,
    }
    assert "B-LINT-REL-USAGE" not in _codes(report, Severity.INFO)


@pytest.mark.parametrize(
    ("removed", "code"),
    [("supersedes", "B-LINT-DUP-NAME"), ("relationship_semantics", "B-LINT-REL-USAGE")],
)
def test_each_declaration_alone_turns_its_warning_into_info(
    gbhi_bundle, host, removed: str, code: str
) -> None:
    report = validate(gbhi_bundle, _descriptor_without(removed), host)
    assert _codes(report, Severity.WARN).get(code) == 1
    assert code not in _codes(report, Severity.INFO)


def test_declared_takeover_still_refuses_an_installed_psychiatry_layer(
    gbhi_bundle, gbhi_descriptor, host
) -> None:
    psych = KnownLayer(
        layer_id="PSYCH",
        version="1.0",
        id_range=(2071500001, 2071500109),
        vocabulary_ids=frozenset({"PSYCHIATRY"}),
    )
    report = validate(gbhi_bundle, gbhi_descriptor.descriptor, host, known_layers=[psych])

    errors = [f for f in report.findings if f.severity is Severity.ERROR]
    assert [f.code for f in errors] == ["B-RANGE-LAYER"]
    assert "PSYCH@1.0" in errors[0].message
    assert "mutually exclusive" in errors[0].message
    assert "CVB PSYCHIATRY" in errors[0].message


def test_descriptor_version_must_match_the_release(gbhi_bundle, host) -> None:
    data = tomllib.loads(GBHI_DESCRIPTOR.read_text(encoding="utf-8"))
    data["layer"]["version"] = "9.9"
    report = validate(gbhi_bundle, Descriptor.model_validate(data), host)
    assert not report.ok
    assert {f.code for f in report.findings if f.severity is Severity.ERROR} == {"A-RELEASE-ID"}


def _edited_release(tmp_path: Path, edit) -> Path:
    """A scratch copy of GBHI 2.1 with its manifest edited."""
    if not GBHI_RELEASE.is_dir():
        pytest.skip("The GBHI 2.1 release is not beside this plugin.")
    folder = shutil.copytree(GBHI_RELEASE, tmp_path / "GBHI-2.1")
    manifest_path = folder / "manifest.json"
    manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    edit(folder, manifest)
    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return folder


def test_table_dropped_from_the_release_is_an_error(tmp_path: Path, gbhi_descriptor, host) -> None:
    def drop_relationships(folder: Path, manifest: dict[str, Any]) -> None:
        for name in ("CONCEPT_RELATIONSHIP_delta.csv", "relationship_metadata.csv"):
            (folder / name).unlink()
            del manifest["files"][name]

    bundle = OmopDeltaAdapter().load(_edited_release(tmp_path, drop_relationships))
    report = validate(bundle, gbhi_descriptor.descriptor, host)
    errors = [(f.code, f.key) for f in report.findings if f.severity is Severity.ERROR]
    assert errors == [("A-FILE-MISSING", "CONCEPT_RELATIONSHIP_delta.csv")]


def test_release_without_a_version_cannot_be_relabelled(tmp_path: Path, host) -> None:
    folder = _edited_release(tmp_path, lambda _folder, manifest: manifest.pop("release"))
    data = tomllib.loads(GBHI_DESCRIPTOR.read_text(encoding="utf-8"))
    data["layer"]["version"] = "9.9"
    report = validate(OmopDeltaAdapter().load(folder), Descriptor.model_validate(data), host)
    assert not report.ok
    errors = [(f.code, f.key) for f in report.findings if f.severity is Severity.ERROR]
    assert errors == [("A-RELEASE-ID", "GBHI@9.9")]
