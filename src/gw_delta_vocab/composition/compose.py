"""Orchestrate one immutable DuckDB profile build."""

import os
import tomllib
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from groundworkers.config import AppConfig
from oa_configurator import Role
from sqlalchemy import Connection, inspect, select
from sqlalchemy.engine import URL

from gw_delta_vocab.adapters.host import SqlHostVocabView
from gw_delta_vocab.adapters.layer_db import duckdb_file, layer_connection
from gw_delta_vocab.adapters.omop_delta import sha256_file
from gw_delta_vocab.composition import maintenance
from gw_delta_vocab.composition.bootstrap import (
    DuckDBBootstrap,
    check_no_wal,
    check_vocab_only,
)
from gw_delta_vocab.composition.classification import (
    MAPPING_FILE,
    ClassificationFiles,
    render_classifications,
    shipped_classifications,
)
from gw_delta_vocab.composition.dialect import DialectOps, Location
from gw_delta_vocab.composition.executor import (
    BaseHandle,
    Executor,
    ProfileOverrideError,
    vocabulary_relation,
)
from gw_delta_vocab.composition.plan import (
    DEFAULT_PROFILE,
    CompositionDescriptor,
    CompositionPlan,
    ProfileTarget,
    TableMode,
    build_plan,
)
from gw_delta_vocab.composition.provenance import write_provenance
from gw_delta_vocab.composition.registry import ProfileRegistry
from gw_delta_vocab.composition.swap import SwapResult, check_serve_path, swap
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.install import InstalledLayer, LayerStore
from gw_delta_vocab.lock import HostIdentity, VocabularyLock

LAYER_CATALOG = "gwdv_layers_input"


@dataclass(frozen=True)
class ComposeResult:
    target: ProfileTarget
    lock: VocabularyLock
    already_built: bool = False
    copy_mode: str | None = None
    timings: tuple[tuple[str, float], ...] = ()
    swap: SwapResult | None = None


def profile_registry(config: GwDeltaVocabConfig, store: LayerStore) -> ProfileRegistry:
    directory = config.profiles_path
    if directory is None:
        raise ValueError("Set profiles_dir under [tools.gw_delta_vocab].")
    directory = directory.resolve()
    layer_path = Path(store.target().database or "")
    protected = (*store.protected_files, layer_path)
    if any(path.is_relative_to(directory) for path in protected):
        raise ValueError("M4-PROFILES-DIR: profiles_dir contains a host or layer_db file.")
    if directory.exists():
        if not directory.is_dir():
            raise ValueError("M4-PROFILES-DIR: profiles_dir must be a directory.")
        _check_directory_aliases(directory, protected)
    registry = ProfileRegistry(directory, config.state_schema)
    if registry.path.is_symlink():
        raise ValueError("M4-PROFILES-DIR: the build registry cannot be a symbolic link.")
    return registry


def _check_directory_aliases(directory: Path, protected: Iterable[Path]) -> None:
    protected_inodes = {
        (stat.st_dev, stat.st_ino) for p in protected if p.exists() for stat in [p.stat()]
    }
    for root, _, files in os.walk(directory):
        for name in files:
            path = Path(root, name)
            if path.exists():
                stat = path.stat()
                if (stat.st_dev, stat.st_ino) in protected_inodes:
                    raise ValueError("M4-PROFILES-DIR: profiles_dir contains a host or layer_db alias.")


def _host_path(app: AppConfig) -> Path:
    database = app.cdm_database
    files = {duckdb_file(database.connection_for_schema_tag(role).url) for role in Role}
    primary = duckdb_file(database.connection.url)
    if primary is None or files != {primary}:
        raise ValueError("M4 requires a single DuckDB host file for all CDM roles.")
    if any(database.schema_for_role(role) not in (None, "main") for role in Role):
        raise ValueError("M4 requires all host CDM roles in main.")
    check_no_wal(primary)
    return primary


def _layer_names(connection: Connection | None, layers: tuple[InstalledLayer, ...]) -> dict[str, str]:
    if connection is None:
        return {}
    names: dict[str, str] = {}
    for layer in layers:
        if not inspect(connection).has_table("relationship", schema=layer.schema_name):
            continue
        source = vocabulary_relation(
            connection, "relationship", ("relationship_id", "relationship_name"), Location(layer.schema_name)
        )
        for rid, name in connection.execute(select(source)):
            if rid in names and names[rid] != name:
                raise ProfileOverrideError("relationship", (rid,))
            names[rid] = name
    return names


def _prepare_plan(
    app: AppConfig, store: LayerStore, host_file: Path, ops: DialectOps
) -> tuple[CompositionPlan, ClassificationFiles, Path]:
    with app.cdm_engine.connect() as connection:
        modes: dict[str, TableMode] = {name: "materialise" for name in check_vocab_only(connection, ops)}
    identity = HostIdentity(
        SqlHostVocabView(app.cdm_session_factory).vocabulary_version(), sha256_file(host_file)
    )
    layer_url = store.target()
    with store.read(layer_url) as connection:
        layers = store.installed(connection)
        descriptors = {
            layer.key: CompositionDescriptor.model_validate(tomllib.loads(layer.descriptor_toml)) for layer in layers
        }
        names = _layer_names(connection, layers)
    plan = build_plan(DEFAULT_PROFILE, layers, descriptors, identity, modes, relationship_names=names)
    classification = render_classifications(shipped_classifications(), plan.derived_rows.classification, names)
    return plan, classification, Path(layer_url.database or "")


def _existing(registry: ProfileRegistry, target: ProfileTarget, lock: VocabularyLock) -> bool:
    records = registry.records(target.profile_hash)
    files_exist = target.path.exists() or target.lock_path.exists()
    if not records and not files_exist and not (target.path.is_symlink() or target.lock_path.is_symlink()):
        return False
    if (
        len(records) == 1 and records[0].profile == target.profile
        and records[0].path == str(target.path) and records[0].status == "built"
        and records[0].lock_sha256 == lock.sha256
        and target.path.is_file() and not target.path.is_symlink()
        and target.lock_path.is_file() and not target.lock_path.is_symlink()
        and sha256_file(target.lock_path) == lock.sha256
    ):
        return True
    raise ValueError(f"M4-UNKNOWN: profile target, lock and build state do not match for {target.path.name}.")


def _append_layers(
    ops: DialectOps, file: Path, layer_db: Path, plan: CompositionPlan, lock: VocabularyLock, base: BaseHandle
) -> None:
    with layer_connection(URL.create("duckdb", database=str(file)), read_only=False) as connection:
        if plan.layers:
            ops.attach_read_only(connection, layer_db, LAYER_CATALOG)
        locations = {
            row.schema: Location(row.schema, LAYER_CATALOG) for row in plan.derived_rows.concept_layer
        }
        Executor(ops).execute(connection, plan, base, Location("main"), locations)
        write_provenance(connection, plan, lock, LAYER_CATALOG)


def _build(
    app: AppConfig, registry: ProfileRegistry, target: ProfileTarget, lock: VocabularyLock,
    plan: CompositionPlan, classification: ClassificationFiles, host_file: Path, layer_db: Path,
    ops: DialectOps, started: float,
) -> ComposeResult:
    with TemporaryDirectory(prefix=".gwdv-build-", dir=registry.directory) as temporary:
        directory = Path(temporary)
        build = ProfileTarget(target.backend, directory / "build.duckdb", target.profile, target.profile_hash)
        begin = perf_counter()
        base, copy_mode, copy_seconds = DuckDBBootstrap().prepare(host_file, build.path, plan.host.cdm_file_sha256)
        copied = perf_counter()
        _append_layers(ops, build.path, layer_db, plan, lock, base)
        inserted = perf_counter()

        build.lock_path.write_bytes(lock.to_bytes())
        database = app.cdm_database
        config = maintenance.derived_config(app.stack, database, build.path, directory / "build.toml")
        predicates = directory / "predclass"
        maintenance.classify(config, predicates, classification)
        classified = perf_counter()
        maintenance.acknowledge(config, database, target)
        baselined = perf_counter()
        mapping = predicates / MAPPING_FILE
        maintenance.verify(config, build, build.lock_path, mapping)

        with ExitStack() as rollback:
            build.path.rename(target.path)
            rollback.callback(target.path.unlink, missing_ok=True)
            build.lock_path.rename(target.lock_path)
            rollback.callback(target.lock_path.unlink, missing_ok=True)
            final = maintenance.derived_config(app.stack, database, target.path, directory / "verify.toml")
            maintenance.verify(final, target, target.lock_path, mapping)
            registry.record(target, lock)
            rollback.pop_all()
    return ComposeResult(
        target, lock, copy_mode=copy_mode,
        timings=(
            ("host copy", copy_seconds), ("copy verification", copied - begin - copy_seconds),
            ("inserts", inserted - copied),
            ("classification", classified - inserted), ("baseline", baselined - classified),
            ("total", perf_counter() - started),
        ),
    )


def compose(app: AppConfig, store: LayerStore) -> ComposeResult:
    started = perf_counter()
    config = GwDeltaVocabConfig.validate_candidate(app.stack)
    host_file = _host_path(app)
    profiles = config.profiles_path
    if profiles is not None and host_file.resolve().is_relative_to(profiles.resolve()):
        raise ValueError(
            "M5-SERVE-CONFIG: this config already serves a built profile; compose from the build config."
        )
    serve = config.serve_path
    if serve is not None:
        check_serve_path(serve, app.stack.loaded_path)
    registry = profile_registry(config, store)
    ops = DialectOps()
    plan, classification, layer_db = _prepare_plan(app, store, host_file, ops)
    digest = plan.profile_hash(version("omop-graph"), classification.sha256)
    path = registry.directory / f"gwdv_p_{plan.profile}__{digest[:16]}.duckdb"
    target = ProfileTarget("duckdb", path, plan.profile, digest)
    lock = VocabularyLock(plan.profile, digest, plan.host, plan.layers, classification.sha256)

    with registry.locked_directory():
        if _existing(registry, target, lock):
            result = ComposeResult(target, lock, already_built=True)
        else:
            result = _build(
                app, registry, target, lock, plan, classification, host_file, layer_db, ops, started
            )
        if serve is None:
            return result
        return replace(result, swap=swap(app.stack, app.cdm_database, target, classification, serve))
