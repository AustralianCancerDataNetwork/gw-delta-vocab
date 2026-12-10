"""Run host maintenance against a derived config in fresh processes."""

import logging
import os
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path

from groundworkers.plugins import Command, CommandStep, GroundworkersError
from oa_configurator import (
    ResolvedCDMDatabase,
    ResolvedVectorStore,
    Role,
    StackConfig,
    save_stack_config,
)

from gw_delta_vocab.composition.classification import ClassificationFiles
from gw_delta_vocab.composition.plan import ProfileTarget

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProfileRouting:
    """Configured databases to route to profile-owned files."""

    database: ResolvedCDMDatabase
    vector_store: ResolvedVectorStore | None = None


def derived_config(
    stack: StackConfig, routing: ProfileRouting, target: ProfileTarget, config_path: Path, *,
    serving: bool = False,
) -> Path:
    """Copy the stack and route its profile databases to their staged or published paths."""
    database = routing.database
    connection = "gwdv_profile_" + target.profile.replace("-", "_")
    file = target.path
    config = stack.model_copy(deep=True)
    entry = config.databases[database.name]
    # Keep the entry name for drift checks. A fresh connection avoids repointing
    # any other database entry that shares the host's connection settings.
    while connection in config.connections:
        connection += "_"
    config.connections[connection] = config.connections[database.connection.name].model_copy(
        update={"database_name": str(file)}
    )
    config.databases[database.name] = entry.model_copy(
        update={"connection": connection, "vocab_connection": None}
    )
    vector_store = routing.vector_store
    if vector_store is not None:
        source = vector_store.database
        alias = "gwdv_profile_vectors"
        while alias in config.connections:
            alias += "_"
        config.connections[alias] = config.connections[source.connection.name].model_copy(
            update={"database_name": str(target.vector_path)}
        )
        config.databases[source.name] = config.databases[source.name].model_copy(update={"connection": alias})
        vector = config.vector_stores[vector_store.name]
        config.vector_stores[vector_store.name] = vector.model_copy(update={"faiss_cache_dir": None})
    if serving:
        provided = config.tools.get("gw_delta_vocab", {})
        config.tools["gw_delta_vocab"] = {
            field: provided[field] for field in ("layer_db", "state_schema") if field in provided
        }
    return save_stack_config(config, config_path)


def run_step(step: CommandStep) -> None:
    command = step.command
    logger.info("Running profile step %s", step.key)
    result = subprocess.run(
        command.argv, env=os.environ | dict(command.environment),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        diagnostics = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
        raise GroundworkersError(
            "QUERY_ERROR", f"Maintenance step exited with status {result.returncode}. {diagnostics}",
            target=step.key,
        )
    logger.info("Completed profile step %s", step.key)


def _executable(name: str) -> str:
    command = shutil.which(name, path=sysconfig.get_path("scripts")) or shutil.which(name)
    if command is None:
        raise GroundworkersError("MISSING_DEPENDENCY", f"Install the {name} command.", target=name)
    return command


def classify(config: Path, directory: Path, inputs: ClassificationFiles) -> None:
    """Preserve host rows and add classifications validated during release intake."""
    from omop_graph.extensions.classification_data import read_classification_files
    from omop_graph.extensions.relationship_classification import (
        HierarchyDirection,
        PredicateKind,
        RelationshipClass,
        RelationshipMapping,
        create_extension_tables,
    )
    from sqlalchemy import insert, inspect, select

    from gw_delta_vocab.adapters.host import open_host_config

    inputs.write(directory)
    classes, mappings = read_classification_files(directory)
    with open_host_config(config) as app:
        database = app.cdm_database
    engine, vocab_engine = database.create_engines(register_claims=False)
    try:
        with engine.begin() as connection:
            if not inspect(connection).has_table("relationship_mapping", schema="main"):
                create_extension_tables(connection, resolved=database)
            existing = {
                (kind, subkind) for kind, subkind in connection.execute(
                    select(RelationshipClass.predicate_kind, RelationshipClass.predicate_subkind)
                )
            }
            new_classes = []
            for row in classes.to_dict("records"):
                if (PredicateKind(row["predicate_kind"]), row["predicate_subkind"]) not in existing:
                    new_classes.append(row | {"predicate_kind": PredicateKind(row["predicate_kind"])})
            if new_classes:
                connection.execute(insert(RelationshipClass), new_classes)
            known = set(connection.scalars(select(RelationshipMapping.relationship_id)))
            new_mappings = []
            for row in mappings.to_dict("records"):
                if row["relationship_id"] in known:
                    continue
                direction = row.get("direction")
                new_mappings.append({
                    "relationship_id": row["relationship_id"], "predicate_kind": PredicateKind(row["predicate_kind"]),
                    "predicate_subkind": row["predicate_subkind"],
                    "direction": HierarchyDirection(direction) if isinstance(direction, str) else None,
                    "generalises": row["generalises"],
                })
            if new_mappings:
                connection.execute(insert(RelationshipMapping), new_mappings)
    finally:
        engine.dispose()
        if vocab_engine is not engine:
            vocab_engine.dispose()


def acknowledge(config: Path, database: ResolvedCDMDatabase, target: ProfileTarget) -> None:
    for role in Role:
        run_step(CommandStep(
            f"baseline-{role.value}",
            Command(
                (
                    _executable("omop-config"), "acknowledge-schema-migration",
                    "--database", database.name, "--schema-tag", role.value,
                    "--reason", f"gw-delta-vocab profile {target.short_hash}",
                ),
                (("OA_CONFIG_PATH", str(config)),),
            ),
        ))


def verify(config: Path, target: ProfileTarget, lock_path: Path, mapping_path: Path) -> None:
    run_step(CommandStep(
        "verify",
        Command(
            (
                sys.executable, "-m", "gw_delta_vocab.composition.verify",
                str(target.path), str(lock_path), str(mapping_path),
            ),
            (("OA_CONFIG_PATH", str(config)),),
        ),
    ))
