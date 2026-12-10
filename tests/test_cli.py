"""Exercise the public setup entry points with a real host configuration."""

import csv
import io
import json
import subprocess
import sys

from gw_delta_vocab.setup_cli import EXIT_FINDINGS, EXIT_OK, EXIT_USAGE, main
from support.bundle_builder import BASE_DESCRIPTOR, write_bundle


def test_installed_cli_accepts_delimited_tables_without_manifest(tmp_path, stack_path):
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
    result = subprocess.run(
        [sys.executable, "-m", "gw_delta_vocab.setup_cli", "validate", str(folder), "--descriptor",
         str(descriptor), "--config-path", str(stack_path), "--json"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == EXIT_OK, result.stderr
    report = json.loads(result.stdout)
    assert report["layer"] == "TST@1.0"
    assert report["summary"]["error"] == 0


def test_errors_exit_1_with_a_bounded_text_report(tmp_path, stack_path):
    folder = write_bundle(tmp_path / "b", manifest_patch={"CONCEPT_delta.csv": {"rows": 7}})
    descriptor = tmp_path / "tst.delta.toml"
    descriptor.write_text(BASE_DESCRIPTOR)
    output = io.StringIO()
    args = ["validate", str(folder), "--descriptor", str(descriptor), "--config-path", str(stack_path)]
    assert main([*args, "--max-per-code", "0"], out=output) == EXIT_FINDINGS
    assert "ROW_COUNT_MISMATCH +1 more" in output.getvalue()
    assert "is invalid" in output.getvalue()
    detailed = io.StringIO()
    assert main([*args, "--json"], out=detailed) == EXIT_FINDINGS
    assert any(row["code"] == "ROW_COUNT_MISMATCH" for row in json.loads(detailed.getvalue())["findings"])


def test_bad_descriptor_is_a_usage_error(tmp_path, stack_path, capsys):
    folder = write_bundle(tmp_path / "b")
    descriptor = tmp_path / "bad.delta.toml"
    descriptor.write_text("[layer]\n")
    assert main(["validate", str(folder), "--descriptor", str(descriptor),
                 "--config-path", str(stack_path)]) == EXIT_USAGE
    assert "descriptor schema" in capsys.readouterr().err


def test_unknown_layout_is_a_usage_error(tmp_path, stack_path, capsys):
    descriptor = tmp_path / "tst.delta.toml"
    descriptor.write_text(BASE_DESCRIPTOR)
    assert main(["validate", str(tmp_path), "--descriptor", str(descriptor),
                 "--config-path", str(stack_path)]) == EXIT_USAGE
    assert "no supported layout" in capsys.readouterr().err
