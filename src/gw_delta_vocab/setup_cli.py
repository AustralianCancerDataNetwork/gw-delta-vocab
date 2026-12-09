"""Out-of-process commands for validating and installing layer releases."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from oa_configurator import ConfigurationError

from gw_delta_vocab.adapters.base import DeltaSourceAdapter, LayoutNotRecognised
from gw_delta_vocab.adapters.host import (
    HostVocabView,
    RecordingHostView,
    SnapshotHostVocabView,
    SqlHostVocabView,
    open_host_config,
)
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.composition.compose import compose, profile_registry
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.descriptor import load_descriptor
from gw_delta_vocab.install import LayerStore, LayerStoreError, install
from gw_delta_vocab.model import DeltaBundle, Severity
from gw_delta_vocab.validate import ValidationReport, validate

EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2

#: Release layouts in detection order.
ADAPTERS: tuple[DeltaSourceAdapter, ...] = (OmopDeltaAdapter(),)


def load_bundle(path: Path) -> DeltaBundle:
    for adapter in ADAPTERS:
        if adapter.detect(path):
            return adapter.load(path)
    layouts = ", ".join(adapter.layout for adapter in ADAPTERS)
    raise LayoutNotRecognised(f"{path} matches no supported layout ({layouts}).")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gw-delta-vocab",
        description="Validate and install OMOP vocabulary layers against a Groundworkers host.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "validate", help="Validate a release folder against its descriptor and the host."
    )
    _release_args(check)
    host = check.add_mutually_exclusive_group()
    _config_arg(host)
    host.add_argument(
        "--offline",
        type=Path,
        metavar="SNAPSHOT",
        help="Validate against a host snapshot file instead of a live host.",
    )
    check.add_argument(
        "--write-snapshot",
        type=Path,
        metavar="SNAPSHOT",
        help="After a live run, write what validation read from the host to this file.",
    )
    check.add_argument("--json", action="store_true", help="Print the report as JSON.")
    check.set_defaults(run=_run_validate)

    add = commands.add_parser("install", help="Validate and install a release into layer_db.")
    _release_args(add)
    _config_arg(add)
    add.set_defaults(run=_run_install)

    layers = commands.add_parser("layers", help="List installed releases and ancestry hashes.")
    _config_arg(layers)
    layers.set_defaults(run=_run_layers)
    compose_parser = commands.add_parser("compose", help="Build the default DuckDB vocabulary profile.")
    _config_arg(compose_parser)
    compose_parser.set_defaults(run=_run_compose)

    profiles = commands.add_parser("profiles", help="List vocabulary profile builds.")
    _config_arg(profiles)
    profiles.set_defaults(run=_run_profiles)
    return parser


def _release_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", type=Path, help="Release folder.")
    parser.add_argument("--descriptor", type=Path, required=True, help="Layer descriptor TOML.")


def _config_arg(parser: argparse.ArgumentParser | argparse._MutuallyExclusiveGroup) -> None:
    parser.add_argument("--config-path", help="Groundworkers stack config (default: OA_CONFIG_PATH).")


@contextmanager
def _validation_context(
    args: argparse.Namespace,
) -> Iterator[tuple[HostVocabView, LayerStore | None]]:
    if args.offline is not None:
        yield SnapshotHostVocabView.from_file(args.offline), None
    else:
        with open_host_config(args.config_path) as app:
            yield SqlHostVocabView(app.cdm_session_factory), LayerStore.from_config(app)


def _run_validate(args: argparse.Namespace, out: TextIO) -> int:
    if args.offline is not None and args.write_snapshot is not None:
        raise ValueError("--write-snapshot needs a live host, not --offline.")
    snapshot_path: Path | None = args.write_snapshot
    if snapshot_path is not None and (snapshot_path.exists() or snapshot_path.is_symlink()):
        raise ValueError(f"--write-snapshot target {snapshot_path} already exists; choose a new file.")
    started = time.perf_counter()
    loaded = load_descriptor(args.descriptor)
    bundle = load_bundle(args.path)
    with _validation_context(args) as (live, store):
        host: HostVocabView = RecordingHostView(live) if snapshot_path else live
        known = store.known_layers(loaded.descriptor) if store is not None else ()
        report = validate(bundle, loaded.descriptor, host, known)
        if snapshot_path is not None and isinstance(host, RecordingHostView):
            _write_new_file(snapshot_path, json.dumps(host.snapshot(), indent=1, ensure_ascii=False))
    elapsed = time.perf_counter() - started
    if args.json:
        payload = report.as_dict() | {
            "descriptor_sha256": loaded.sha256,
            "seconds": round(elapsed, 3),
        }
        json.dump(payload, out, indent=2, ensure_ascii=False)
        out.write("\n")
    else:
        _print_report(report, elapsed, out)
    return report.exit_code


def _run_install(args: argparse.Namespace, out: TextIO) -> int:
    started = time.perf_counter()
    loaded = load_descriptor(args.descriptor)
    bundle = load_bundle(args.path)
    with open_host_config(args.config_path) as app:
        store = LayerStore.from_config(app)
        if store is None:
            raise LayerStoreError("Set layer_db under [tools.gw_delta_vocab] before installing.")
        result = install(store, bundle, loaded, SqlHostVocabView(app.cdm_session_factory))

    elapsed = time.perf_counter() - started
    if result.report is not None:
        _print_report(result.report, elapsed, out)
        if not result.report.ok:
            return EXIT_FINDINGS
    if result.layer is not None:
        layer = result.layer
        action = "already installed" if result.already_installed else "installed"
        out.write(
            f"{layer.label} {action} in {layer.schema_name} "
            f"ancestry={layer.ancestry_count} hash={layer.ancestry_sha256} "
            f"structure={layer.structure_count} ({elapsed:.2f}s)\n"
        )
    return EXIT_OK


def _run_layers(args: argparse.Namespace, out: TextIO) -> int:
    with open_host_config(args.config_path) as app:
        store = LayerStore.from_config(app)
        if store is None:
            raise LayerStoreError("Set layer_db under [tools.gw_delta_vocab] to list layers.")
        layers = store.layers()
    if not layers:
        out.write("No installed layers.\n")
    for layer in layers:
        out.write(
            f"{layer.layer_id}  {layer.version}  installed  "
            f"validated-against={layer.host_vocab_version}  "
            f"ancestry={layer.ancestry_count}  hash={layer.ancestry_sha256}\n"
        )
    return EXIT_OK


def _run_compose(args: argparse.Namespace, out: TextIO) -> int:
    with open_host_config(args.config_path) as app:
        store = LayerStore.from_config(app)
        if store is None:
            raise LayerStoreError("Set layer_db under [tools.gw_delta_vocab] before composing.")
        result = compose(app, store)
    target = result.target
    action = "already built" if result.already_built else "built"
    out.write(f"{target.profile} {target.short_hash} {action}\n")
    out.write(f"{target.path}\n{target.lock_path}\n")
    if result.copy_mode is not None:
        out.write(f"Host copy via {result.copy_mode}\n")
        for step, seconds in result.timings:
            out.write(f"{step}: {seconds:.3f}s\n")
    if result.swap is None:
        out.write("Not swapped: set serve_config under [tools.gw_delta_vocab] to serve the profile.\n")
    elif result.swap.changed:
        out.write(f"Swapped: {result.swap.serve_path} now serves {target.short_hash}; "
                  "restart the server that reads it.\n")
    else:
        out.write(f"Already serving: {result.swap.serve_path}\n")
    return EXIT_OK


def _run_profiles(args: argparse.Namespace, out: TextIO) -> int:
    with open_host_config(args.config_path) as app:
        store = LayerStore.from_config(app)
        if store is None:
            raise LayerStoreError("Set layer_db under [tools.gw_delta_vocab] to list profiles.")
        registry = profile_registry(GwDeltaVocabConfig.validate_candidate(app.stack), store)
        records = registry.records()
    if not records:
        out.write("No built profiles.\n")
    for record in records:
        lock_path = Path(record.path).with_suffix(".vocab.lock.json")
        lock = json.loads(lock_path.read_bytes())
        layers = ",".join(f"{row['id']}@{row['version']}" for row in lock["layers"]) or "(none)"
        out.write(
            f"{record.profile}  {record.profile_hash[:16]}  {record.status}  "
            f"host={record.host_vocab_version}  layers={layers}  lock={record.lock_sha256}\n"
        )
    return EXIT_OK


def _write_new_file(path: Path, text: str) -> None:
    """Create ``path``; never replace an existing file or follow a link (``x`` = O_EXCL)."""
    with path.open("x", encoding="utf-8") as stream:
        stream.write(text + "\n")


def _print_report(report: ValidationReport, elapsed: float, out: TextIO) -> None:
    for finding in report.findings:
        out.write(
            f"{finding.severity.value:5}  {finding.code:22}  {finding.table}:{finding.key}  "
            f"{finding.message}\n"
        )
    counts = ", ".join(f"{report.count(s)} {s.value}" for s in Severity)
    verdict = "valid" if report.ok else "INVALID"
    out.write(
        f"\n{report.layer} ({report.layout}) against host {report.host_vocabulary_version}: "
        f"{verdict}; {counts}; {elapsed:.2f}s\n"
    )


def main(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    args = _build_parser().parse_args(argv)
    stream = out if out is not None else sys.stdout
    try:
        return args.run(args, stream)
    except (ConfigurationError, LayoutNotRecognised, ValueError, OSError) as exc:
        print(f"gw-delta-vocab: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
