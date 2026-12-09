"""``gw-delta-vocab validate`` exit codes and output, offline against the host snapshot."""

from __future__ import annotations

import csv
import io
import json
import shutil
import subprocess
import sysconfig
from pathlib import Path

import pytest

from bundle_builder import BASE_DESCRIPTOR, write_bundle
from conftest import GBHI_DESCRIPTOR, GBHI_RELEASE, HOST_SNAPSHOT
from gw_delta_vocab.setup_cli import EXIT_FINDINGS, EXIT_OK, EXIT_USAGE, main


def _run(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(list(argv), out=out), out.getvalue()


def test_gbhi_validates_offline_as_json() -> None:
    if not GBHI_RELEASE.is_dir():
        pytest.skip("The GBHI 2.1 release is not beside this plugin.")
    code, output = _run(
        "validate", str(GBHI_RELEASE), "--descriptor", str(GBHI_DESCRIPTOR),
        "--offline", str(HOST_SNAPSHOT), "--json",
    )
    report = json.loads(output)
    assert code == EXIT_OK
    assert report["layer"] == "GBHI@2.1"
    assert report["summary"] == {"error": 0, "warn": 15, "info": 11}
    assert len(report["descriptor_sha256"]) == 64


def test_installed_cli_accepts_generic_omop_tables_without_a_manifest(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "delta")
    (folder / "manifest.json").unlink()
    concept_path = folder / "CONCEPT_delta.csv"
    with concept_path.open(newline="") as stream:
        rows = list(csv.reader(stream))
    concept_path.unlink()
    with (folder / "concept.csv").open("w", newline="") as stream:
        csv.writer(stream, delimiter="\t").writerows(rows)
    descriptor = tmp_path / "layer.delta.toml"
    descriptor.write_text(BASE_DESCRIPTOR)
    command = shutil.which("gw-delta-vocab", path=sysconfig.get_path("scripts"))
    assert command is not None

    result = subprocess.run(
        [command, "validate", str(folder), "--descriptor", str(descriptor),
         "--offline", str(HOST_SNAPSHOT), "--json"],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["layer"] == "TST@1.0"
    assert report["layout"] == "omop_delta"
    assert report["summary"]["error"] == 0


def test_errors_exit_1_with_a_text_report(tmp_path: Path) -> None:
    folder = write_bundle(tmp_path / "b", manifest_patch={"CONCEPT_delta.csv": {"rows": 7}})
    descriptor = tmp_path / "tst.delta.toml"
    descriptor.write_text(BASE_DESCRIPTOR)
    code, output = _run(
        "validate", str(folder), "--descriptor", str(descriptor), "--offline", str(HOST_SNAPSHOT)
    )
    assert code == EXIT_FINDINGS
    assert "A-ROWCOUNT" in output
    assert "INVALID" in output


def test_bad_descriptor_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = write_bundle(tmp_path / "b")
    descriptor = tmp_path / "bad.delta.toml"
    descriptor.write_text("[layer]\n")
    code, _ = _run("validate", str(folder), "--descriptor", str(descriptor), "--offline", str(HOST_SNAPSHOT))
    assert code == EXIT_USAGE
    assert "descriptor schema" in capsys.readouterr().err


def test_unknown_layout_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    descriptor = tmp_path / "tst.delta.toml"
    descriptor.write_text(BASE_DESCRIPTOR)
    code, _ = _run("validate", str(tmp_path), "--descriptor", str(descriptor), "--offline", str(HOST_SNAPSHOT))
    assert code == EXIT_USAGE
    assert "no supported layout" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_write_snapshot_never_replaces_an_existing_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    descriptor = tmp_path / "tst.delta.toml"
    descriptor.write_text(BASE_DESCRIPTOR)
    target = descriptor if kind == "file" else tmp_path / "link.json"
    if kind == "symlink":
        target.symlink_to(tmp_path / "victim.duckdb")
    folder = write_bundle(tmp_path / "b")

    code, _ = _run(
        "validate", str(folder), "--descriptor", str(descriptor),
        "--config-path", str(tmp_path / "unused.toml"), "--write-snapshot", str(target),
    )
    assert code == EXIT_USAGE
    assert "already exists" in capsys.readouterr().err
    assert descriptor.read_text() == BASE_DESCRIPTOR
    assert not (tmp_path / "victim.duckdb").exists()


def test_exclusive_write_refuses_a_path_created_meanwhile(tmp_path: Path) -> None:
    from gw_delta_vocab.setup_cli import _write_new_file

    target = tmp_path / "snapshot.json"
    _write_new_file(target, "{}")
    with pytest.raises(FileExistsError):
        _write_new_file(target, "[]")
    assert target.read_text() == "{}\n"
