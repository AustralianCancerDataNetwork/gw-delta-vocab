"""Validate releases and install an immutable layer in the plugin-owned DuckDB file."""

from __future__ import annotations

import hashlib
import logging
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from groundworkers.config import AppConfig
from oa_configurator import ResolvedCDMDatabase, Resolver, Role
from sqlalchemy import Connection, column, inspect, select, table
from sqlalchemy.engine import URL, make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from gw_delta_vocab.adapters.host import HostVocabulary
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
    read_layer_concepts,
    registry_tables,
    write_layer_tables,
)
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.descriptor import Descriptor, IdsSection, LoadedDescriptor
from gw_delta_vocab.findings import FindingCode
from gw_delta_vocab.model import DeltaBundle, Finding, InstalledLayer, Severity
from gw_delta_vocab.reserved import KnownLayer
from gw_delta_vocab.validate import ValidationReport, validate

logger = logging.getLogger(__name__)


class _InstallConflict(LayerStoreError):
    """A valid release conflicts with an existing layer or schema."""

    def __init__(self, code: FindingCode, message: str) -> None:
        self.finding_code = code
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
class InstallResult:
    report: ValidationReport | None
    layer: InstalledLayer | None = None
    already_installed: bool = False


@dataclass(frozen=True)
class LayerDraft:
    layer: InstalledLayer
    bundle: DeltaBundle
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
    def read(self, target: URL) -> Generator[Connection | None]:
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
            for layer in expected:
                if layer.layer_id == draft.layer.layer_id:
                    _delete_layer(connection, self.state_schema, layer)
            _create_layer(connection, self.state_schema, draft)

    def uninstall(self, layer_id: str) -> InstalledLayer | None:
        """Remove the active layer and its stored rows in one transaction."""
        target = self.target()
        if not Path(target.database or "").exists():
            return None
        with self._writable(target) as connection:
            layer = next((row for row in self.installed(connection) if row.layer_id == layer_id), None)
            if layer is not None:
                _delete_layer(connection, self.state_schema, layer)
            return layer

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
    def _writable(self, target: URL, *schemas: str) -> Generator[Connection]:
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
        if record.layer_id == excluding.layer.id:
            continue
        # Historical descriptors need only the ID range and takeover for this check.
        ids = IdsSection.model_validate(tomllib.loads(record.descriptor_toml)["ids"])
        schema = record.schema_name
        concepts = read_layer_concepts(connection, schema)
        known.append(
            KnownLayer(
                record.layer_id,
                record.version,
                ids.range,
                _stored_ids(connection, schema, "vocabulary", "vocabulary_id"),
                _stored_ids(connection, schema, "concept_class", "concept_class_id"),
                _stored_ids(connection, schema, "relationship", "relationship_id"),
                _stored_ids(connection, schema, "domain", "domain_id"),
                frozenset(concepts),
                ids.takes_over_block,
                concepts,
            )
        )
    return tuple(known)


def _layer_schema(descriptor: Descriptor) -> str:
    key = f"{descriptor.layer.id}\0{descriptor.layer.version}".encode()
    return f"gwdv_l_{hashlib.sha256(key).hexdigest()[:20]}"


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
            "LAYER_CONTENT_CONFLICT",
            f"{record.label} is already installed with different content. Use a new version.",
        )
    return None


def install(
    store: LayerStore,
    bundle: DeltaBundle,
    loaded: LoadedDescriptor,
    host: HostVocabulary,
) -> InstallResult:
    """Validate and install an immutable release, replacing any older active version."""
    descriptor = loaded.descriptor
    logger.info("Validating layer %s", descriptor.layer_key)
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
        finding = Finding(
            exc.finding_code, Severity.ERROR, "layer", descriptor.layer_key, str(exc)
        )
        refused = report.with_finding(finding)
        if not key_is_installed and not _try_record_refusal(store, target, key, refused):
            refused = refused.with_finding(_unrecorded_refusal(refused))
        return InstallResult(refused)

    logger.info("Installed layer %s", draft.layer.label)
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
        "REFUSAL_UNRECORDED",
        Severity.WARNING,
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
        "HOST_VOCABULARY_VERSION",
        Severity.WARNING,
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
    layer = InstalledLayer(
        descriptor.layer.id,
        descriptor.layer.version,
        _layer_schema(descriptor),
        loaded.text,
        loaded.sha256,
        report.bundle_sha256,
        report.host_vocabulary_version,
    )
    return LayerDraft(layer, bundle, report, validated_at)


def _create_layer(connection: Connection, state_schema: str, draft: LayerDraft) -> None:
    layer = draft.layer
    if layer.schema_name in connection.scalars(
        select(column("schema_name")).select_from(
            table("schemata", schema="information_schema")
        )
    ):
        raise _InstallConflict(
            "LAYER_SCHEMA_CONFLICT",
            f"Schema {layer.schema_name} already exists. Check for a conflicting layer key.",
        )

    connection.execute(CreateSchema(state_schema, if_not_exists=True))
    registry, _ = registry_tables(state_schema)
    registry.metadata.create_all(connection)
    connection.execute(CreateSchema(layer.schema_name))
    write_layer_tables(connection, layer.schema_name, draft.bundle)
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


def _delete_layer(connection: Connection, state_schema: str, layer: InstalledLayer) -> None:
    registry, findings = registry_tables(state_schema)
    connection.execute(DropSchema(layer.schema_name, cascade=True))
    for relation in (findings, registry):
        connection.execute(relation.delete().where(relation.c.layer_id == layer.layer_id))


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
