"""Orchestrate one immutable DuckDB profile build."""

import logging
import os
import shutil
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from groundworkers.config import AppConfig
from groundworkers.plugins import GroundworkersError
from oa_configurator import Role
from omop_alchemy.cdm.model.vocabulary import Concept
from sqlalchemy import inspect
from sqlalchemy.engine import URL

from gw_delta_vocab.adapters.host import HostVocabulary
from gw_delta_vocab.adapters.layer_db import duckdb_file, layer_connection
from gw_delta_vocab.adapters.layer_tables import (
    OMOP_TABLES,
    create_missing_vocab_tables,
    read_layer_rows,
)
from gw_delta_vocab.ancestry import Ancestry, build_profile_ancestry
from gw_delta_vocab.composition import maintenance
from gw_delta_vocab.composition.ancestry import apply_ancestry
from gw_delta_vocab.composition.bootstrap import (
    DuckDBBootstrap,
    check_no_wal,
    check_vocab_only,
)
from gw_delta_vocab.composition.catalog import DuckDBCatalog, Location
from gw_delta_vocab.composition.classification import (
    MAPPING_FILE,
    ClassificationFiles,
    profile_classifications,
)
from gw_delta_vocab.composition.embeddings import (
    EmbeddingPlan,
    plan_embeddings,
    populate_embeddings,
    prepare_embeddings,
)
from gw_delta_vocab.composition.executor import Executor
from gw_delta_vocab.composition.mappings import (
    add_self_mappings,
    apply_remapped_relationships,
)
from gw_delta_vocab.composition.plan import (
    DEFAULT_PROFILE,
    ComposerVersions,
    CompositionPlan,
    ProfileTarget,
    build_plan,
)
from gw_delta_vocab.composition.provenance import write_provenance
from gw_delta_vocab.composition.registry import (
    ProfileRegistry,
    record_profile,
    recover_profile,
)
from gw_delta_vocab.composition.swap import SwapResult, check_serve_path, swap
from gw_delta_vocab.config import GwDeltaVocabConfig, ProfileConfig
from gw_delta_vocab.descriptor import Descriptor, parse_descriptor
from gw_delta_vocab.files import (
    FileStamp,
    cached_sha256,
    file_stamp,
    remember_sha256,
    sha256_file,
)
from gw_delta_vocab.install import LayerStore
from gw_delta_vocab.lock import HostIdentity, VocabularyLock
from gw_delta_vocab.model import DeltaBundle, Finding, Severity, SourceInfo
from gw_delta_vocab.ownership import is_hierarchy_concept
from gw_delta_vocab.references import reference_ids

LAYER_CATALOG = "gwdv_layers_input"
logger = logging.getLogger(__name__)


class ProfileFindingsError(RuntimeError):
    def __init__(self, findings: tuple[Finding, ...]) -> None:
        self.findings = findings
        super().__init__("Selected layers cannot be composed.")


@dataclass(frozen=True)
class ComposeResult:
    target: ProfileTarget
    lock: VocabularyLock
    already_built: bool = False
    copy_mode: str | None = None
    timings: tuple[tuple[str, float], ...] = ()
    swap: SwapResult | None = None
    findings: tuple[Finding, ...] = ()


@dataclass(frozen=True)
class ComposeOptions:
    profile: str = DEFAULT_PROFILE
    rebuild: bool = False
    dry_run: bool = False


@dataclass(frozen=True)
class _InputFiles:
    host: Path
    layers: Path
    host_stamp: FileStamp
    layer_stamp: FileStamp | None
    hash_cache: Path
    host_digest: str

    def confirm(self) -> None:
        """Reject a build that would mix vocabulary or layer generations."""
        check_no_wal(self.host)
        if file_stamp(self.host) != self.host_stamp or file_stamp(self.layers) != self.layer_stamp:
            raise GroundworkersError("BACKEND_UNAVAIL", "Composition inputs changed. Retry the build.")


@dataclass(frozen=True)
class _Prepared:
    files: _InputFiles
    plan: CompositionPlan
    classification: ClassificationFiles
    ancestry: Ancestry
    embeddings: EmbeddingPlan
    notes: tuple[Finding, ...] = ()

    @property
    def findings(self) -> tuple[Finding, ...]:
        return self.ancestry.findings + self.notes


@dataclass(frozen=True)
class _Publication:
    target: ProfileTarget
    lock: VocabularyLock
    prepared: _Prepared


def profile_registry(config: GwDeltaVocabConfig, store: LayerStore) -> ProfileRegistry:
    directory = config.profiles_path
    if directory is None:
        raise GroundworkersError("INVALID_INPUT", "Configure profiles_dir before composing.", target="profiles_dir")
    directory = directory.resolve()
    layer_path = Path(store.target().database or "")
    protected = (*store.protected_files, layer_path)
    if any(path.is_relative_to(directory) for path in protected):
        raise GroundworkersError("INVALID_INPUT", "profiles_dir contains a host or layer_db file.", target="profile")
    if directory.exists():
        if not directory.is_dir():
            raise GroundworkersError("INVALID_INPUT", "profiles_dir must be a directory.", target="profile")
        _check_directory_aliases(directory, protected)
    registry = ProfileRegistry(directory, config.state_schema)
    if registry.path.is_symlink():
        raise GroundworkersError("INVALID_INPUT", "the build registry cannot be a symbolic link.", target="profile")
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
                    raise GroundworkersError("INVALID_INPUT", "profiles_dir contains a host or layer_db alias.", target="profile")


def _host_path(app: AppConfig) -> Path:
    database = app.cdm_database
    files = {duckdb_file(database.connection_for_schema_tag(role).url) for role in Role}
    primary = duckdb_file(database.connection.url)
    if primary is None or files != {primary}:
        raise GroundworkersError("INVALID_INPUT", "Compose requires a single DuckDB host file for all CDM roles.", target="cdm_database")
    if any(database.schema_for_role(role) not in (None, "main") for role in Role):
        raise GroundworkersError("INVALID_INPUT", "Compose requires all host CDM roles in main.", target="cdm_database")
    check_no_wal(primary)
    return primary


def _check_references(
    bundles: tuple[tuple[DeltaBundle, Descriptor], ...], host: HostVocabulary,
) -> dict[int, Concept]:
    """Check references again using exactly the layer selection and host being built."""
    referenced = [(descriptor.layer_key, reference_ids(bundle)) for bundle, descriptor in bundles]
    local = {row.concept_id for bundle, _ in bundles for row in bundle.concept}
    all_ids = set(local)
    for _, columns in referenced:
        all_ids.update(*columns.values())
    host_concepts = host.concepts(all_ids)
    missing = all_ids - host_concepts.keys() - local
    if missing:
        raise ProfileFindingsError(tuple(
            Finding(
                "REFERENCE_MISSING", Severity.ERROR, table, f"{layer}:{column}={cid}",
                "Reference is absent from this profile's host and selected layers.",
            )
            for layer, columns in referenced
            for (table, column), ids in columns.items()
            for cid in sorted(ids & missing)
        ))
    return host_concepts


def _prepare_plan(
    app: AppConfig, store: LayerStore, files: _InputFiles, profile: str, recipe: ProfileConfig,
) -> _Prepared:
    layer_ids = recipe.layers
    with app.cdm_engine.connect() as connection:
        tables = check_vocab_only(connection, DuckDBCatalog())
        preserve = inspect(connection).has_table("relationship_mapping", schema="main")
    host = HostVocabulary(app.cdm_session_factory)
    identity = HostIdentity(host.vocabulary_version(), files.host_digest)
    layer_url = store.target()
    with store.read(layer_url) as connection:
        by_id = {row.layer_id: row for row in store.installed(connection)}
        absent = set(layer_ids) - by_id.keys()
        if absent:
            raise GroundworkersError(
                "INVALID_INPUT", f"Profile names uninstalled layers: {', '.join(sorted(absent))}.",
                target=profile, hint="Install the named layers or update the profile configuration.",
            )
        layers = tuple(by_id[layer_id] for layer_id in layer_ids)
        notes = _unselected_notes(profile, layer_ids, by_id)
        descriptors = {layer.key: parse_descriptor(layer.descriptor_toml).descriptor for layer in layers}
        bundles = (
            tuple(
                (read_layer_rows(connection, layer.schema_name, SourceInfo(files.layers, "installed", None, {})),
                 descriptors[layer.key])
                for layer in layers
            )
            if connection is not None else ()
        )
    names = {
        row.relationship_id: row.relationship_name
        for bundle, _ in bundles for row in bundle.relationship
    }
    optional = {
        model.__tablename__ for model in OMOP_TABLES
        if any(getattr(bundle, model.__tablename__) for bundle, _ in bundles)
    }
    chosen_tables = tuple(set(tables) | optional)
    plan = build_plan(profile, layers, descriptors, identity, chosen_tables, relationship_names=names)
    host_concepts = _check_references(bundles, host)
    ancestry = build_profile_ancestry(bundles, host, host_concepts=host_concepts)
    failures = tuple(row for row in ancestry.findings if row.severity is Severity.ERROR)
    if failures:
        raise ProfileFindingsError(failures)
    with app.cdm_session_factory() as session:
        classification = profile_classifications(session, plan.derived_rows.classification, preserve_host=preserve)
    embedded = recipe.embedded_layers
    standard = {
        layer.layer_id: [row.concept_id for row in bundle.concept if row.is_standard and is_hierarchy_concept(row)]
        for layer, (bundle, _) in zip(layers, bundles, strict=True)
    }
    ids = [cid for layer_id in embedded for cid in standard[layer_id]]
    skipped = {layer_id: rows for layer_id, rows in standard.items() if layer_id not in embedded and rows}
    # Without an embedded layer the profile serves the configured store as it is.
    remove_ids = [cid for cid, _ in ancestry.retirements] if embedded else []
    if embedded:
        retained_ids = set(ids) | {
            cid for cid, concept in host_concepts.items()
            if concept.is_standard and is_hierarchy_concept(concept)
        }
        remove_ids.extend(
            cid for rows in skipped.values() for cid in rows if cid not in retained_ids
        )
    vectors = plan_embeddings(app, ids, remove_ids)
    embeddings = replace(
        vectors, layers=embedded if vectors.identity else (),
        unembedded=sum(len(rows) for rows in skipped.values()),
    )
    retained = len(ancestry.retirements) if not embedded and app.vector_store is not None else 0
    notes += _skipped_notes({layer: len(rows) for layer, rows in skipped.items()}, retained)
    return _Prepared(files, plan, classification, ancestry, embeddings, notes)


def _unselected_notes(profile: str, layer_ids: tuple[str, ...], installed: Iterable[str]) -> tuple[Finding, ...]:
    if layer_ids or not (available := sorted(installed)):
        return ()
    return (Finding(
        "PROFILE_HAS_NO_LAYERS", Severity.WARNING, "profile", profile,
        f"Profile {profile!r} selects no layers, so it holds the host vocabulary only. "
        f"Installed layers: {', '.join(available)}.",
    ),)


def _skipped_notes(skipped: dict[str, int], retained: int) -> tuple[Finding, ...]:
    """Report layers left out of the profile vector store, and retirements left in the served one."""
    parts = []
    if skipped:
        parts.append(f"{sum(skipped.values())} standard concepts from {', '.join(skipped)} are skipped by embed_layers.")
    if retained:
        parts.append(f"{retained} retired host concepts are not removed from the configured vector store.")
    if not parts:
        return ()
    return (Finding("EMBEDDINGS_SKIPPED", Severity.INFO, "concept", ",".join(skipped) or "retired", " ".join(parts)),)


def _existing(registry: ProfileRegistry, target: ProfileTarget, lock: VocabularyLock) -> bool:
    records = registry.records(target.profile_hash)
    files_exist = target.path.exists() or target.lock_path.exists() or target.vector_path.exists()
    if not records and not files_exist and not (target.path.is_symlink() or target.lock_path.is_symlink()):
        return False
    if (
        len(records) == 1 and records[0].profile == target.profile
        and Path(records[0].path).name == target.path.name and records[0].status == "built"
        and records[0].lock_sha256 == lock.sha256
        and target.path.is_file() and not target.path.is_symlink()
        and (lock.vector is None or (target.vector_path.is_file() and not target.vector_path.is_symlink()))
        and target.lock_path.is_file() and not target.lock_path.is_symlink()
        and sha256_file(target.lock_path) == lock.sha256
    ):
        return True
    raise GroundworkersError("INVALID_INPUT", f"profile target, lock and build state do not match for {target.path.name}.", target="profile", hint="Use --rebuild when files from a known build are missing.")


def _append_layers(file: Path, prepared: _Prepared, lock: VocabularyLock) -> int:
    ops = DuckDBCatalog()
    plan, ancestry = prepared.plan, prepared.ancestry
    main = Location("main")
    with layer_connection(URL.create("duckdb", database=str(file)), read_only=False) as connection:
        if plan.layers:
            ops.attach_read_only(connection, prepared.files.layers, LAYER_CATALOG)
        locations = {
            row.schema: Location(row.schema, LAYER_CATALOG) for row in plan.derived_rows.concept_layer
        }
        existing = ops.tables(connection, main)
        create_missing_vocab_tables(connection, (recipe.table for recipe in plan.tables if recipe.table not in existing))
        Executor(ops).execute(connection, plan, main, locations)
        apply_remapped_relationships(connection, ancestry.remaps)
        apply_ancestry(connection, ancestry)
        write_provenance(connection, plan, lock, LAYER_CATALOG, ancestry)
        return add_self_mappings(connection) if plan.layers else 0


def _publish_verified(
    app: AppConfig, registry: ProfileRegistry, publication: _Publication,
    build: ProfileTarget, mapping: Path,
) -> None:
    target, lock = publication.target, publication.lock
    publication.prepared.files.confirm()
    check_no_wal(build.path)
    staged = [(build.path, target.path), (build.lock_path, target.lock_path)]
    if lock.vector is not None:
        check_no_wal(build.vector_path)
        staged.append((build.vector_path, target.vector_path))
    with ExitStack() as rollback:
        record_profile(registry, target, lock, status="publishing")
        rollback.callback(registry.remove, target.profile_hash)
        for source, destination in staged:
            source.rename(destination)
            rollback.callback(destination.unlink, missing_ok=True)
        routing = maintenance.ProfileRouting(app.cdm_database, app.vector_store if lock.vector else None)
        final = maintenance.derived_config(app.stack, routing, target, build.path.parent / "verify.toml")
        maintenance.verify(final, target, target.lock_path, mapping)
        publication.prepared.files.confirm()
        record_profile(registry, target, lock)
        rollback.pop_all()


def _build(app: AppConfig, registry: ProfileRegistry, publication: _Publication) -> ComposeResult:
    started = perf_counter()
    target, lock, prepared = publication.target, publication.lock, publication.prepared
    with TemporaryDirectory(prefix=".gwdv-build-", dir=registry.directory) as temporary:
        directory = Path(temporary)
        (directory / ".gwdv-owner").touch(exist_ok=False)
        build = replace(target, path=directory / "build.duckdb")
        copy_mode, copy_seconds = DuckDBBootstrap().prepare(prepared.files.host, build.path, lock.host.cdm_file_sha256)
        copied = perf_counter()
        prepared.files.confirm()
        mapped = _append_layers(build.path, prepared, lock)
        inserted = perf_counter()
        build.lock_path.write_bytes(lock.to_bytes())
        prepare_embeddings(prepared.embeddings, build.vector_path)
        routing = maintenance.ProfileRouting(app.cdm_database, app.vector_store if lock.vector else None)
        config = maintenance.derived_config(app.stack, routing, build, directory / "build.toml")
        populate_embeddings(prepared.embeddings, config)
        embedded = perf_counter()
        predicates = directory / "predclass"
        maintenance.classify(config, predicates, prepared.classification)
        classified = perf_counter()
        maintenance.acknowledge(config, app.cdm_database, target)
        baselined = perf_counter()
        mapping = predicates / MAPPING_FILE
        maintenance.verify(config, build, build.lock_path, mapping)
        _publish_verified(app, registry, publication, build, mapping)

    findings = prepared.findings
    if mapped:
        findings += (Finding(
            "MAPS_TO_SELF_DERIVED", Severity.INFO, "concept_relationship", "self",
            f"Derived {mapped} self mapping relationship rows for valid standard layer concepts.",
        ),)
    return ComposeResult(
        target, lock, copy_mode=copy_mode, findings=findings,
        timings=(
            ("host copy", copy_seconds), ("copy verification", copied - started - copy_seconds),
            ("inserts", inserted - copied), ("embedding store", embedded - inserted),
            ("classification", classified - embedded), ("baseline", baselined - classified),
            ("total", perf_counter() - started),
        ),
    )


def _publication(directory: Path, prepared: _Prepared) -> _Publication:
    plan, ancestry, embeddings = prepared.plan, prepared.ancestry, prepared.embeddings
    versions = ComposerVersions(version("omop-graph"), version("gw-delta-vocab"), version("oa-configurator"))
    classification = prepared.classification.sha256
    digest = plan.profile_hash(versions, classification, embeddings.identity, embeddings.layers)
    path = directory / f"gwdv_p_{plan.profile}__{digest[:16]}.duckdb"
    target = ProfileTarget("duckdb", path, plan.profile, digest)
    lock = VocabularyLock(
        plan.profile, digest, plan.host, plan.layers, classification,
        versions.composer, versions.configurator, versions.graph, ancestry.sha256, embeddings.identity,
        embedded_layers=embeddings.layers,
        standard_layer_concepts=len(embeddings.concepts) + embeddings.unembedded,
        missing_embeddings=embeddings.unembedded + (0 if embeddings.identity else len(embeddings.concepts)),
    )
    return _Publication(target, lock, prepared)


def _build_or_reuse(
    app: AppConfig, registry: ProfileRegistry, publication: _Publication, *, rebuild: bool,
) -> ComposeResult:
    target, lock, prepared = publication.target, publication.lock, publication.prepared
    files = prepared.files
    files.confirm()
    remember_sha256(files.hash_cache, files.host, files.host_digest, files.host_stamp)
    for stale in registry.directory.glob(".gwdv-build-*"):
        marker = stale / ".gwdv-owner"
        if not stale.is_symlink() and marker.is_file() and not marker.is_symlink():
            shutil.rmtree(stale)
    recover_profile(registry, target, lock, rebuild=rebuild)
    if _existing(registry, target, lock):
        return ComposeResult(target, lock, already_built=True, findings=prepared.findings)
    logger.info("Building profile %s %s", target.profile, target.short_hash)
    return _build(app, registry, publication)


def compose(app: AppConfig, store: LayerStore, options: ComposeOptions = ComposeOptions()) -> ComposeResult:
    """Build a selected profile from the host and its active layer versions."""
    config = GwDeltaVocabConfig.validate_candidate(app.stack)
    profile = options.profile
    if profile not in config.profiles:
        raise GroundworkersError("INVALID_INPUT", f"Unknown profile {profile!r}.", target=profile)
    host_file = _host_path(app)
    profiles = config.profiles_path
    if profiles is not None and host_file.is_relative_to(profiles.resolve()):
        raise GroundworkersError("INVALID_INPUT", "Compose needs the build config.", target=str(host_file))
    serve = config.serve_path
    if serve is not None:
        check_serve_path(serve, app.stack.loaded_path)
    registry = profile_registry(config, store)
    host_stamp = file_stamp(host_file)
    if host_stamp is None:
        raise GroundworkersError("NOT_FOUND", "The host database is missing.", target=str(host_file))
    layer_path = Path(store.target().database or "")
    hash_cache = registry.directory / ".gwdv-host-hash.json"
    files = _InputFiles(
        host_file, layer_path, host_stamp, file_stamp(layer_path), hash_cache, cached_sha256(host_file, hash_cache),
    )
    prepared = _prepare_plan(app, store, files, profile, config.profiles[profile])
    files.confirm()
    publication = _publication(registry.directory, prepared)
    if options.dry_run:
        return ComposeResult(publication.target, publication.lock, findings=prepared.findings)
    with registry.locked_directory():
        result = _build_or_reuse(app, registry, publication, rebuild=options.rebuild)
        if serve is None:
            return result
        routing = maintenance.ProfileRouting(app.cdm_database, app.vector_store if publication.lock.vector else None)
        return replace(result, swap=swap(app.stack, routing, publication.target, prepared.classification, serve))
