"""Run host maintenance against a derived config in fresh processes."""

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

from groundworkers.application.setup.maintenance_runs import Command, CommandStep
from oa_configurator import ResolvedCDMDatabase, Role, StackConfig, save_stack_config

from gw_delta_vocab.composition.classification import ClassificationFiles
from gw_delta_vocab.composition.plan import ProfileTarget


def derived_config(
    stack: StackConfig, database: ResolvedCDMDatabase, file: Path, config_path: Path,
    connection: str = "gwdv_profile_build",
) -> Path:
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
    return save_stack_config(config, config_path)


def run_step(step: CommandStep) -> None:
    command = step.command
    result = subprocess.run(
        command.argv, env=os.environ | dict(command.environment),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        diagnostics = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
        raise ValueError(f"M4-{step.key.upper()}: exited {result.returncode}.\n{diagnostics}")


def _executable(name: str) -> str:
    command = shutil.which(name, path=sysconfig.get_path("scripts")) or shutil.which(name)
    if command is None:
        raise ValueError(f"M4 requires the installed {name} command.")
    return command


def classify(config: Path, directory: Path, inputs: ClassificationFiles) -> None:
    inputs.write(directory)
    run_step(CommandStep(
        "classification",
        Command(
            (_executable("omop-graph"), "relationship-classification", "--pred-class-dir", str(directory), "--strict"),
            (("OA_CONFIG_PATH", str(config)),),
        ),
    ))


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
