"""Validate releases and install an immutable layer in the plugin-owned DuckDB file."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from groundworkers.config import AppConfig
from oa_configurator import ResolvedCDMDatabase, Resolver, Role
from sqlalchemy import Connection, column, inspect, select, table
from sqlalchemy.engine import URL, make_url
from sqlalchemy.schema import CreateSchema

from gw_delta_vocab.adapters.host import HostVocabView
from gw_delta_vocab.adapters.layer_db import (
    LayerConnectionError,
    LayerStoreError,
    check_database_ownership,
    duckdb_file,
    layer_connection,
    validate_target,
)
from gw_delta_vocab.adapters.layer_tables import (
    insert_batches,
    registry_tables,
    write_layer_tables,
)
from gw_delta_vocab.ancestry import Ancestry, orphan_finding
from gw_delta_vocab.closure import StructureRow
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.descriptor import Descriptor, IdsSection, LoadedDescriptor
from gw_delta_vocab.model import DeltaBundle, Finding, Severity
from gw_delta_vocab.reserved import KnownLayer
from gw_delta_vocab.validate import ValidationReport, validate


class _InstallConflict(LayerStoreError):
    """A valid release conflicts with an existing layer or schema."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def host_files(config: AppConfig) -> tuple[Path, ...]:
    cdm = config.cdm_database
    connections = [cdm.connection, cdm.vocab_connection]
    connections.extend(cdm.connection_for_schema_tag(role) for role in Role)
    if config.vector_store is not None:
        connections.append(config.vector_store.database.connection)
    return tuple(
        dict.fromkeys(
            path for conn in connections if (path := duckdb_file(conn.url)) is not None
        )
    )


@dataclass(frozen=True)
class InstalledLayer:
    layer_id: str
    version: str
    schema_name: str
    descriptor_toml: str
    descriptor_sha256: str
    bundle_sha256: str
    host_vocab_version: str
    ancestry_count: int
    ancestry_sha256: str
    structure_count: int

    @property
    def key(self) -> tuple[str, str]:
        return self.layer_id, self.version

    @property
    def label(self) -> str:
        return f"{self.layer_id}@{self.version}"


@dataclass(frozen=True)
class InstallResult:
    report: ValidationReport | None
    layer: InstalledLayer | None = None
    already_installed: bool = False


@dataclass(frozen=True)
class LayerDraft:
    layer: InstalledLayer
    bundle: DeltaBundle
    ancestry: Ancestry
    structure: tuple[StructureRow, ...]
    report: ValidationReport
    validated_at: datetime


@dataclass(frozen=True)
class LayerStore:
    url: URL
    state_schema: str
    protected_files: tuple[Path, ...] = ()

    @classmethod
    def from_config(cls, app: AppConfig) -> LayerStore | None:
        config = GwDeltaVocabConfig.validate_candidate(app.stack)
        if config.layer_db is None:
            return None
        database = Resolver(app.stack).resolve_database(config.layer_db)
        if not isinstance(database, ResolvedCDMDatabase):
            raise LayerStoreError("layer_db must reference a CDM database entry.")
        return cls(
            make_url(database.connection.url), config.state_schema, host_files(app)
        )

    def target(self, *schemas: str) -> URL:
        path = validate_target(
            self.url, self.protected_files, (self.state_schema, *schemas)
        )
        return self.url.set(database=str(path))

    @contextmanager
    def read(self, target: URL) -> Iterator[Connection | None]:
        path = Path(target.database or "")
        if not path.exists():
            yield None
            return
        with layer_connection(target, read_only=True) as connection:
            check_database_ownership(connection, path)
            yield connection

    def installed(self, connection: Connection | None) -> tuple[InstalledLayer, ...]:
        registry, _ = registry_tables(self.state_schema)
        if connection is None or not inspect(connection).has_table(
            "layer", schema=self.state_schema
        ):
            return ()
        statement = (
            select(
                *(registry.c[field] for field in InstalledLayer.__dataclass_fields__)
            )
            .where(registry.c.status == "installed")
            .order_by(registry.c.layer_id, registry.c.version)
        )
        return tuple(
            InstalledLayer(**row) for row in connection.execute(statement).mappings()
        )

    def layers(self) -> tuple[InstalledLayer, ...]:
        with self.read(self.target()) as connection:
            return self.installed(connection)

    def known_layers(self, excluding: Descriptor) -> tuple[KnownLayer, ...]:
        with self.read(self.target()) as connection:
            return _known_layers(connection, self.installed(connection), excluding)

    def write(
        self,
        draft: LayerDraft,
        target: URL,
        expected: tuple[InstalledLayer, ...],
    ) -> None:
        with self._writable(target, draft.layer.schema_name) as connection:
            if self.installed(connection) != expected:
                raise LayerStoreError(
                    "The installed layers changed during validation. Retry the install."
                )
            _create_layer(connection, self.state_schema, draft)

    def record_refusal(
        self,
        target: URL,
        key: tuple[str, str],
        report: ValidationReport,
    ) -> None:
        with self._writable(target) as connection:
            # Recheck inside the write transaction in case the layer was installed
            # after the caller read the registry.
            if any(layer.key == key for layer in self.installed(connection)):
                return
            connection.execute(CreateSchema(self.state_schema, if_not_exists=True))
            registry, _ = registry_tables(self.state_schema)
            registry.metadata.create_all(connection)
            _write_findings(connection, self.state_schema, key, report)

    @contextmanager
    def _writable(self, target: URL, *schemas: str) -> Iterator[Connection]:
        if self.target(*schemas) != target:
            raise LayerStoreError(
                "The layer database path changed during validation. Retry the install."
            )
        with layer_connection(target, read_only=False) as connection:
            check_database_ownership(connection, Path(target.database or ""))
            yield connection


def _stored_ids(
    connection: Connection,
    schema: str,
    table_name: str,
    id_column: str,
) -> frozenset[Any]:
    stored = table(table_name, column(id_column), schema=schema)
    return frozenset(connection.scalars(select(stored.c[id_column])))


def _known_layers(
    connection: Connection | None,
    records: tuple[InstalledLayer, ...],
    excluding: Descriptor,
) -> tuple[KnownLayer, ...]:
    if connection is None:
        return ()
    known = []
    for record in records:
        if record.key == (excluding.layer.id, excluding.layer.version):
            continue
        # Historical descriptors need only the ID range and takeover for this check.
        ids = IdsSection.model_validate(tomllib.loads(record.descriptor_toml)["ids"])
        schema = record.schema_name
        known.append(
            KnownLayer(
                record.layer_id,
                record.version,
                ids.range,
                _stored_ids(connection, schema, "vocabulary", "vocabulary_id"),
                _stored_ids(connection, schema, "concept_class", "concept_class_id"),
                _stored_ids(connection, schema, "relationship", "relationship_id"),
                _stored_ids(connection, schema, "domain", "domain_id"),
                _stored_ids(connection, schema, "concept", "concept_id"),
                ids.takes_over_block,
            )
        )
    return tuple(known)


def _layer_schema(descriptor: Descriptor) -> str:
    slug = re.sub(
        r"[^a-z0-9]", "_", f"{descriptor.layer.id}_{descriptor.layer.version}".lower()
    )
    return f"gwdv_l_{slug}"


def _existing_install(
    records: tuple[InstalledLayer, ...], loaded: LoadedDescriptor, bundle: DeltaBundle
) -> InstalledLayer | None:
    descriptor = loaded.descriptor
    for record in records:
        if record.key != (descriptor.layer.id, descriptor.layer.version):
            continue
        if (record.bundle_sha256, record.descriptor_sha256) == (
            bundle.source.bundle_sha256,
            loaded.sha256,
        ):
            return record
        raise _InstallConflict(
            "M3-INSTALL-CONTENT",
            f"{record.label} is already installed with different content. Use a new version.",
        )
    return None


def install(
    store: LayerStore,
    bundle: DeltaBundle,
    loaded: LoadedDescriptor,
    host: HostVocabView,
) -> InstallResult:
    descriptor = loaded.descriptor
    schema = _layer_schema(descriptor)
    if schema == store.state_schema:
        raise LayerStoreError("The layer schema matches the configured state_schema.")
    target = store.target(schema)
    try:
        with store.read(target) as connection:
            records = store.installed(connection)
            known = _known_layers(connection, records, descriptor)
    except (LayerConnectionError, OSError):
        # Host and release validation can still expose a refusal while the
        # registry is inaccessible. A successful install still needs the registry.
        report = validate(bundle, descriptor, host)
        if report.ok:
            raise
        return InstallResult(report.with_finding(_unrecorded_refusal(report)))

    report = validate(bundle, descriptor, host, known)
    key = (descriptor.layer.id, descriptor.layer.version)
    key_is_installed = any(record.key == key for record in records)
    if not report.ok:
        if not key_is_installed and not _try_record_refusal(store, target, key, report):
            report = report.with_finding(_unrecorded_refusal(report))
        return InstallResult(report)

    try:
        existing = _existing_install(records, loaded, bundle)
        if existing is not None:
            return _already_installed(existing, report)
        draft = _build_layer(bundle, loaded, report)
        store.write(draft, target, records)
    except _InstallConflict as exc:
        if not key_is_installed:
            finding = Finding(
                exc.code, Severity.ERROR, "layer", descriptor.layer_key, str(exc)
            )
            refused = report.with_finding(finding)
            if not _try_record_refusal(store, target, key, refused):
                return InstallResult(refused.with_finding(_unrecorded_refusal(refused)))
        raise

    return InstallResult(draft.report, draft.layer)


def _try_record_refusal(
    store: LayerStore,
    target: URL,
    key: tuple[str, str],
    report: ValidationReport,
) -> bool:
    try:
        store.record_refusal(target, key, report)
    except (LayerStoreError, OSError):
        return False
    return True


def _unrecorded_refusal(report: ValidationReport) -> Finding:
    return Finding(
        "M3-INSTALL-UNRECORDED",
        Severity.WARN,
        "layer",
        report.layer,
        "The install refusal was not recorded because the layer database was unavailable.",
    )


def _already_installed(
    layer: InstalledLayer, report: ValidationReport
) -> InstallResult:
    if layer.host_vocab_version == report.host_vocabulary_version:
        return InstallResult(None, layer, already_installed=True)
    warning = Finding(
        "M3-HOST-VERSION",
        Severity.WARN,
        "layer",
        layer.label,
        f"Installed against host vocabulary {layer.host_vocab_version!r}. "
        f"The current host vocabulary is {report.host_vocabulary_version!r}.",
    )
    return InstallResult(report.with_finding(warning), layer, already_installed=True)


def _build_layer(
    bundle: DeltaBundle,
    loaded: LoadedDescriptor,
    report: ValidationReport,
) -> LayerDraft:
    validated_at = datetime.now(UTC)
    descriptor = loaded.descriptor
    ancestry = report.ancestry
    assert ancestry is not None, "Successful validation produces ancestry."
    structure = report.structure
    orphan = orphan_finding(bundle, descriptor, ancestry, structure)
    if orphan is not None:
        report = report.with_finding(orphan)
    layer = InstalledLayer(
        descriptor.layer.id,
        descriptor.layer.version,
        _layer_schema(descriptor),
        loaded.text,
        loaded.sha256,
        report.bundle_sha256,
        report.host_vocabulary_version,
        len(ancestry.rows),
        ancestry.sha256,
        len(structure),
    )
    return LayerDraft(layer, bundle, ancestry, structure, report, validated_at)


def _create_layer(connection: Connection, state_schema: str, draft: LayerDraft) -> None:
    layer = draft.layer
    if layer.schema_name in connection.scalars(
        select(column("schema_name")).select_from(
            table("schemata", schema="information_schema")
        )
    ):
        raise _InstallConflict(
            "M3-INSTALL-SCHEMA",
            f"Schema {layer.schema_name} already exists. Check for a conflicting layer key.",
        )

    connection.execute(CreateSchema(state_schema, if_not_exists=True))
    registry, _ = registry_tables(state_schema)
    registry.metadata.create_all(connection)
    connection.execute(CreateSchema(layer.schema_name))
    write_layer_tables(
        connection, layer.schema_name, draft.bundle, draft.ancestry, draft.structure
    )
    _write_findings(connection, state_schema, layer.key, draft.report)
    # DuckDB cannot rename a schema. Publish the registry entry last, in the
    # same transaction as the final schema and its data.
    connection.execute(
        registry.insert().values(
            **vars(layer),
            source_path=str(draft.bundle.source.path.resolve()),
            validated_at=draft.validated_at,
            installed_at=datetime.now(UTC),
            status="installed",
        )
    )


def _write_findings(
    connection: Connection,
    state_schema: str,
    key: tuple[str, str],
    report: ValidationReport,
) -> None:
    _, findings = registry_tables(state_schema)
    layer_id, version = key
    connection.execute(
        findings.delete().where(
            findings.c.layer_id == layer_id, findings.c.version == version
        )
    )
    insert_batches(
        connection,
        findings,
        (
            {
                "layer_id": layer_id,
                "version": version,
                "ordinal": ordinal,
                "code": finding.code,
                "severity": finding.severity.value,
                "table_name": finding.table,
                "finding_key": finding.key,
                "message": finding.message,
            }
            for ordinal, finding in enumerate(report.findings)
        ),
    )
