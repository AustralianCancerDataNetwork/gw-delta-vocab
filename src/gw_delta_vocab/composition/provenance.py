"""L2 tables written into every composed profile."""

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Connection,
    MetaData,
    String,
    Table,
    literal,
    select,
)

from gw_delta_vocab.composition.dialect import Location
from gw_delta_vocab.composition.executor import vocabulary_relation
from gw_delta_vocab.composition.plan import PROVENANCE_VERSION, CompositionPlan
from gw_delta_vocab.lock import VocabularyLock


def provenance_tables() -> tuple[Table, Table, Table]:
    metadata = MetaData(schema="main")
    layers = Table(
        "concept_layer", metadata,
        Column("concept_id", BigInteger, primary_key=True, autoincrement=False),
        Column("layer_id", String, primary_key=True),
        Column("layer_version", String, primary_key=True),
        Column("role", String, nullable=False),
        Column("target_scope", String, nullable=False),
        Column("trust", String),
        Column("caveat_ids", JSON, nullable=False),
    )
    overrides = Table(
        "concept_override", metadata,
        Column("layer_id", String, nullable=False),
        Column("type", String, nullable=False),
        Column("table", String, nullable=False),
        Column("key", JSON, nullable=False),
        Column("before", JSON),
        Column("after", JSON),
        Column("status", String, nullable=False),
    )
    profile = Table(
        "gwdv_profile", metadata,
        Column("profile", String, primary_key=True),
        Column("profile_hash", String(64), nullable=False),
        Column("lock_sha256", String(64), nullable=False),
        Column("lock_contract_version", String, nullable=False),
        Column("provenance_contract_version", String, nullable=False),
    )
    return layers, overrides, profile


def write_provenance(
    connection: Connection, plan: CompositionPlan, lock: VocabularyLock, layer_catalog: str
) -> None:
    layers, _, profile = provenance_tables()
    profile.metadata.create_all(connection, checkfirst=False)
    for row in plan.derived_rows.concept_layer:
        source = vocabulary_relation(connection, "concept", ("concept_id",), Location(row.schema, layer_catalog))
        columns = select(
            source.c.concept_id,
            literal(row.layer_id),
            literal(row.layer_version),
            literal(row.role),
            literal(row.role),
            literal(None),
            literal(list(row.caveat_ids), type_=JSON()),
        )
        connection.execute(layers.insert().from_select(list(layers.c.keys()), columns))
    connection.execute(
        profile.insert().values(
            profile=lock.profile, profile_hash=lock.profile_hash, lock_sha256=lock.sha256,
            lock_contract_version=lock.contract_version, provenance_contract_version=PROVENANCE_VERSION,
        )
    )
