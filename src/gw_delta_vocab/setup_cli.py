"""Validate, install and compose OMOP vocabulary layers."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
from collections import Counter
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import current_thread, main_thread
from time import perf_counter
from typing import TYPE_CHECKING, TextIO
from uuid import uuid4

from groundworkers.plugins import GroundworkersError
from oa_configurator import ConfigurationError

from gw_delta_vocab.adapters.base import DeltaSourceAdapter, LayoutNotRecognised
from gw_delta_vocab.adapters.host import HostVocabulary, open_host_config
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.descriptor import DescriptorError, load_descriptor
from gw_delta_vocab.install import LayerStore, install
from gw_delta_vocab.model import DeltaBundle, Finding, Severity
from gw_delta_vocab.validate import ValidationReport, validate

if TYPE_CHECKING:
    from gw_delta_vocab.composition.compose import ComposeResult
    from gw_delta_vocab.composition.registry import BuildRecord, ProfileRegistry

EXIT_OK, EXIT_FINDINGS, EXIT_USAGE, EXIT_FAILURE = 0, 1, 2, 3
ADAPTERS: tuple[DeltaSourceAdapter, ...] = (OmopDeltaAdapter(),)
logger = logging.getLogger(__name__)


def load_bundle(path: Path) -> DeltaBundle:
    """Read a recognized release without modifying its files."""
    if not path.exists():
        raise GroundworkersError("NOT_FOUND", "Release path does not exist.", target=str(path))
    for adapter in ADAPTERS:
        if adapter.detect(path):
            return adapter.load(path)
    layouts = ", ".join(adapter.layout for adapter in ADAPTERS)
    raise GroundworkersError(
        "INVALID_INPUT", f"Release path matches no supported layout ({layouts}).",
        target=str(path), hint="Point to an OMOP delta release folder.",
    )


def _count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Expected a non-negative integer.") from exc
    if count < 0:
        raise argparse.ArgumentTypeError("Expected a non-negative integer.")
    return count


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gw-delta-vocab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text, run in (
        ("validate", "Validate a release against the host and installed layers.", _run_validate),
        ("install", "Install or replace an active layer.", _run_install),
        ("uninstall", "Remove an active layer.", _run_uninstall),
        ("layers", "List active layers.", _run_layers),
        ("compose", "Build a profile and update the configured serve file.", _run_compose),
        ("profiles", "List or prune profile builds.", _run_profiles),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("--config-path", help="Groundworkers stack configuration file.")
        command.set_defaults(run=run)
        if name in {"validate", "install"}:
            command.add_argument("path", type=Path, help="Release folder.")
            command.add_argument("--descriptor", type=Path, required=True, help="Layer descriptor TOML.")
        if name in {"validate", "install", "compose"}:
            command.add_argument("--show", choices=["warning", "info"], default="warning")
            command.add_argument("--max-per-code", type=_count, default=10)
        if name in {"validate", "install", "compose", "profiles", "layers"}:
            command.add_argument("--json", action="store_true", help="Print full JSON output.")
        if name == "uninstall":
            command.add_argument("layer_id", help="Active layer identifier.")
        if name == "compose":
            command.add_argument("--profile", default="default", help="Configured profile to build.")
            command.add_argument("--rebuild", action="store_true", help="Recover a build with missing files.")
            command.add_argument("--dry-run", action="store_true", help="Compute the profile without writing it.")
        if name == "profiles":
            command.add_argument("--prune", action="store_true", help="Keep the served build and recent builds.")
            command.add_argument("--keep", type=_count, default=2, help="Number of additional builds to keep.")
    return parser


def _require_store(store: LayerStore | None) -> LayerStore:
    if store is None:
        raise GroundworkersError(
            "INVALID_INPUT", "Set layer_db in the plugin configuration.",
            target="tools.gw_delta_vocab.layer_db",
        )
    return store


def _run_validate(args: argparse.Namespace, out: TextIO) -> int:
    started = perf_counter()
    loaded, bundle = load_descriptor(args.descriptor), load_bundle(args.path)
    with open_host_config(args.config_path) as app:
        store = LayerStore.from_config(app)
        known = store.known_layers(loaded.descriptor) if store else ()
        report = validate(bundle, loaded.descriptor, HostVocabulary(app.cdm_session_factory), known)
    _report(report, perf_counter() - started, args, out, descriptor_sha256=loaded.sha256)
    return report.exit_code


def _run_install(args: argparse.Namespace, out: TextIO) -> int:
    started = perf_counter()
    loaded, bundle = load_descriptor(args.descriptor), load_bundle(args.path)
    with open_host_config(args.config_path) as app:
        store = _require_store(LayerStore.from_config(app))
        result = install(store, bundle, loaded, HostVocabulary(app.cdm_session_factory))
    layer = result.layer
    action = "already installed" if result.already_installed else "installed"
    extra = {"installed_layer": layer.label if layer else None, "already_installed": result.already_installed}
    if result.report is not None:
        _report(result.report, perf_counter() - started, args, out, **extra)
    elif args.json:
        _json(extra, out)
    if layer is not None and not args.json:
        out.write(f"{layer.label} {action} in {layer.schema_name}\n")
    return result.report.exit_code if result.report else EXIT_OK


def _run_uninstall(args: argparse.Namespace, out: TextIO) -> int:
    with open_host_config(args.config_path) as app:
        layer = _require_store(LayerStore.from_config(app)).uninstall(args.layer_id)
    if layer is None:
        raise GroundworkersError("NOT_FOUND", "Layer is not installed.", target=args.layer_id)
    out.write(f"Uninstalled {layer.label}\n")
    return EXIT_OK


def _run_layers(args: argparse.Namespace, out: TextIO) -> int:
    with open_host_config(args.config_path) as app:
        layers = _require_store(LayerStore.from_config(app)).layers()
    if args.json:
        _json([
            {"id": layer.layer_id, "version": layer.version, "validated_against": layer.host_vocab_version}
            for layer in layers
        ], out)
    else:
        for layer in layers:
            out.write(f"{layer.label}  validated against {layer.host_vocab_version}\n")
        if not layers:
            out.write("No installed layers.\n")
    return EXIT_OK


def _run_compose(args: argparse.Namespace, out: TextIO) -> int:
    from gw_delta_vocab.composition.compose import (
        ComposeOptions,
        ProfileFindingsError,
        compose,
    )
    from gw_delta_vocab.composition.executor import ProfileOverrideError

    try:
        with open_host_config(args.config_path) as app:
            store = _require_store(LayerStore.from_config(app))
            result = compose(app, store, ComposeOptions(args.profile, args.rebuild, args.dry_run))
    except (ProfileFindingsError, ProfileOverrideError) as exc:
        findings = exc.findings if isinstance(exc, ProfileFindingsError) else (exc.finding,)
        if args.json:
            _json({"findings": [row.as_dict() for row in findings]}, out)
        else:
            _findings(findings, args, out)
        return EXIT_FINDINGS
    _compose_report(result, args, out)
    return EXIT_OK


def _compose_report(result: ComposeResult, args: argparse.Namespace, out: TextIO) -> None:
    target = result.target
    if args.json:
        _json({
            "profile": target.profile, "hash": target.profile_hash, "path": str(target.path),
            "lock_path": str(target.lock_path), "already_built": result.already_built,
            "dry_run": args.dry_run, "served": str(result.swap.serve_path) if result.swap else None,
            "findings": [row.as_dict() for row in result.findings],
        }, out)
        return
    _findings(result.findings, args, out)
    action = "planned" if args.dry_run else "already built" if result.already_built else "built"
    out.write(f"{target.profile} {target.short_hash} {action}\n{target.path}\n{target.lock_path}\n")
    if result.copy_mode:
        out.write(f"Host copy via {result.copy_mode}\n")
        for step, seconds in result.timings:
            out.write(f"{step} {seconds:.3f}s\n")
    if result.swap and result.swap.changed:
        out.write(f"{result.swap.serve_path} now points to {target.short_hash}. Restart the serving process.\n")


def _run_profiles(args: argparse.Namespace, out: TextIO) -> int:
    from gw_delta_vocab.composition.compose import profile_registry
    from gw_delta_vocab.composition.registry import prune_profiles
    from gw_delta_vocab.serving import served_hash

    with open_host_config(args.config_path) as app:
        store = _require_store(LayerStore.from_config(app))
        settings = GwDeltaVocabConfig.validate_candidate(app.stack)
        registry = profile_registry(settings, store)
        served = served_hash(settings.serve_path)
        if args.prune:
            prune_profiles(registry, serve_path=settings.serve_path, keep=args.keep)
        records = registry.records()
    rows = [_profile_row(registry, record, served) for record in records]
    if args.json:
        _json(rows, out)
    elif rows:
        _print_profiles(rows, out)
    else:
        out.write("No built profiles.\n")
    return EXIT_OK


def _profile_row(registry: ProfileRegistry, record: BuildRecord, served: str | None) -> dict[str, object]:
    from gw_delta_vocab.composition.registry import owned_profile_path
    from gw_delta_vocab.files import sha256_file

    path = owned_profile_path(registry, record)
    lock = path.with_suffix(".vocab.lock.json")
    exists = path.is_file() and lock.is_file()
    try:
        valid = exists and sha256_file(lock) == record.lock_sha256
        layers = json.loads(lock.read_bytes()).get("layers", []) if valid else []
    except (OSError, ValueError):
        valid, layers = False, []
    return asdict(record) | {
        "path": str(path), "exists": exists, "valid_lock": valid, "served": record.profile_hash == served, "layers": layers,
    }


def _print_profiles(rows: Sequence[dict[str, object]], out: TextIO) -> None:
    for row in rows:
        state = row["status"] if row["valid_lock"] else "invalid" if row["exists"] else "missing"
        selected = "  served" if row["served"] else ""
        out.write(f"{row['profile']}  {str(row['profile_hash'])[:16]}  {state}{selected}  {row['path']}\n")


def _json(value: object, out: TextIO) -> None:
    json.dump(value, out, indent=2, ensure_ascii=False, default=str)
    out.write("\n")


def _findings(rows: Sequence[Finding], args: argparse.Namespace, out: TextIO) -> None:
    if not rows:
        return
    counts = Counter((row.code, row.severity.value) for row in rows)
    out.write("Code                               Severity  Count\n")
    for (code, severity), count in sorted(counts.items()):
        out.write(f"{code:34} {severity:8} {count:6}\n")
    shown: Counter[str] = Counter()
    suppressed: Counter[str] = Counter()
    for row in rows:
        if args.show != "info" and row.severity is Severity.INFO:
            continue
        if shown[row.code] >= args.max_per_code:
            suppressed[row.code] += 1
            continue
        shown[row.code] += 1
        out.write(f"{row.severity.value:7} {row.code} {row.table}:{row.key} {row.message}\n")
    for code, count in sorted(suppressed.items()):
        out.write(f"{code} +{count} more\n")


def _report(report: ValidationReport, elapsed: float, args: argparse.Namespace, out: TextIO, **extra: object) -> None:
    if args.json:
        _json(report.as_dict() | {"seconds": round(elapsed, 3)} | extra, out)
    else:
        _findings(report.findings, args, out)
        verdict = "valid" if report.ok else "invalid"
        out.write(f"{report.layer} is {verdict} against host {report.host_vocabulary_version} ({elapsed:.2f}s)\n")


def _terminate(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


@contextmanager
def _handle_termination() -> Generator[None]:
    if current_thread() is not main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def main(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    """Run a setup command and return its documented exit status."""
    args = _parser().parse_args(argv)
    try:
        with _handle_termination():
            return args.run(args, out or sys.stdout)
    except GroundworkersError as exc:
        target = f" [{exc.target}]" if exc.target else ""
        hint = f" {exc.hint}" if exc.hint else ""
        print(f"gw-delta-vocab: {exc.code}{target} {exc}{hint}", file=sys.stderr)
        return EXIT_USAGE if exc.code in {"INVALID_INPUT", "NOT_FOUND"} else EXIT_FAILURE
    except (ConfigurationError, DescriptorError, LayoutNotRecognised) as exc:
        print(f"gw-delta-vocab: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception:
        incident = uuid4().hex
        logger.exception("Setup failure (incident_id=%s)", incident)
        print(f"gw-delta-vocab: Operation failed. Incident ID {incident}.", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
