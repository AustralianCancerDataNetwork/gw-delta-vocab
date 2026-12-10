"""SQLAlchemy Core tables for the layer registry and stored OMOP rows."""

from collections.abc import Iterable, Sequence
from itertools import batched
from typing import Any, cast

from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Source_To_Concept_Map,
)
from sqlalchemy import (
    JSON,
    Column,
    Connection,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    select,
)

from gw_delta_vocab.adapters.layer_db import LayerStoreError
from gw_delta_vocab.model import RELEASE_MODELS, DeltaBundle, SourceInfo

BATCH_SIZE = 5000
OMOP_TABLES = tuple(RELEASE_MODELS.values())
# Host tables compose carries through unchanged; no layer writes them. See _UNSUPPORTED_TABLES
# in adapters/omop_delta.py for why source_to_concept_map is here.
HOST_ONLY_TABLES = (Source_To_Concept_Map,)


def registry_tables(schema: str) -> tuple[Table, Table]:
    metadata = MetaData(schema=schema)
    layers = Table(
        "layer",
        metadata,
        Column("layer_id", String, primary_key=True),
        Column("version", String, nullable=False),
        Column("schema_name", String, nullable=False),
        Column("descriptor_toml", Text, nullable=False),
        Column("descriptor_sha256", String(64), nullable=False),
        Column("bundle_sha256", String(64), nullable=False),
        Column("source_path", Text, nullable=False),
        Column("host_vocab_version", String, nullable=False),
        Column("validated_at", DateTime(timezone=True), nullable=False),
        Column("installed_at", DateTime(timezone=True), nullable=False),
        Column("status", String, nullable=False),
        UniqueConstraint("schema_name"),
    )
    findings = Table(
        "validation_finding",
        metadata,
        Column("layer_id", String, primary_key=True),
        Column("version", String, primary_key=True),
        Column("ordinal", Integer, primary_key=True, autoincrement=False),
        Column("code", String, nullable=False),
        Column("severity", String, nullable=False),
        Column("table_name", String, nullable=False),
        Column("finding_key", Text, nullable=False),
        Column("message", Text, nullable=False),
    )
    return layers, findings


def _omop_table(metadata: MetaData, source: Table) -> Table:
    # A delta can refer to rows outside this schema. Keep keys and OMOP column
    # definitions, and leave cross-table references to the release validator.
    columns = (
        Column(
            col.name,
            col.type,
            nullable=col.nullable,
            primary_key=col.primary_key,
            autoincrement=False,
        )
        for col in source.columns
    )
    return Table(source.name, metadata, *columns)


def _provenance_table(metadata: MetaData) -> Table:
    return Table(
        "provenance",
        metadata,
        Column("subject_type", String, nullable=False),
        Column("subject_key", JSON, nullable=False),
        Column("confidence", Float),
        Column("predicate_id", Text),
        Column("mapping_justification", Text),
        Column("mapping_provider", Text),
        Column("author_id", Text),
        Column("author_label", Text),
        Column("reviewer_id", Text),
        Column("reviewer_label", Text),
        Column("mapping_tool", Text),
        Column("mapping_tool_version", Text),
    )


def insert_batches(
    connection: Connection, table: Table, rows: Iterable[dict[str, object]]
) -> None:
    for chunk in batched(rows, BATCH_SIZE):
        connection.execute(table.insert(), list(chunk))


def _write_table(connection: Connection, table: Table, rows: Sequence[object]) -> None:
    table.create(connection)
    sort_columns = list(table.primary_key.columns) or list(table.columns)[:2]
    rows = sorted(
        rows, key=lambda row: tuple(getattr(row, c.name) for c in sort_columns)
    )
    insert_batches(
        connection,
        table,
        ({col.name: getattr(row, col.name) for col in table.columns} for row in rows),
    )
    count = connection.scalar(select(func.count()).select_from(table))
    if count != len(rows):
        raise LayerStoreError(
            f"Layer table {table.name} has {count} rows, expected {len(rows)}."
        )


def write_layer_tables(connection: Connection, schema: str, bundle: DeltaBundle) -> None:
    """Persist the release rows, including shipped ancestry as source data."""
    metadata = MetaData(schema=schema)
    for model in OMOP_TABLES:
        table = _omop_table(metadata, cast(Table, model.__table__))
        _write_table(connection, table, getattr(bundle, table.name) or ())
    _write_table(connection, _provenance_table(metadata), bundle.provenance)


def read_layer_concepts(connection: Connection, schema: str) -> dict[int, Concept]:
    """Read concepts needed to validate references to other installed layers."""
    relation = _omop_table(MetaData(schema=schema), cast(Table, Concept.__table__))
    return {
        row["concept_id"]: Concept(**row) for row in connection.execute(select(relation)).mappings()
    }


def create_missing_vocab_tables(connection: Connection, tables: Iterable[str]) -> None:
    """Create profiles' optional OMOP tables when the source host omits them."""
    metadata = MetaData(schema="main")
    selected = set(tables)
    for model in OMOP_TABLES:
        if model.__tablename__ in selected:
            _omop_table(metadata, cast(Table, model.__table__)).create(connection, checkfirst=True)


def read_layer_rows(connection: Connection, schema: str, source: SourceInfo) -> DeltaBundle:
    """Read stored OMOP rows without consulting the original source directory."""
    metadata = MetaData(schema=schema)
    values: dict[str, Any] = {}
    for model in OMOP_TABLES:
        table = _omop_table(metadata, cast(Table, model.__table__))
        values[table.name] = tuple(model(**row) for row in connection.execute(select(table)).mappings())
    return DeltaBundle(source=source, **values)
