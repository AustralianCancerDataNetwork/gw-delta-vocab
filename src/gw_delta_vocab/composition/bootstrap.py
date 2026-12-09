"""Prepare a DuckDB profile by copying a closed, vocabulary-only host database."""

import ctypes
import os
import platform
import shutil
import subprocess
from pathlib import Path
from time import perf_counter

from sqlalchemy import Connection, text

from gw_delta_vocab.adapters.omop_delta import sha256_file
from gw_delta_vocab.composition.dialect import DialectOps, Location
from gw_delta_vocab.composition.executor import OMOP_KEYS, BaseHandle

CLASSIFICATION_TABLES = frozenset({"relationship_class", "relationship_mapping"})
PROVENANCE_SCHEMA = "oa_configurator_provenance"


def check_no_wal(path: Path) -> None:
    wal = path.with_name(f"{path.name}.wal")
    if wal.exists() or wal.is_symlink():
        raise ValueError(f"M4-HOST-WAL: {path.name} has a WAL. Compose requires a checkpointed host.")


def check_vocab_only(connection: Connection, ops: DialectOps) -> tuple[str, ...]:
    catalog = ops.current_catalog(connection)
    relations = tuple(
        connection.execute(
            text(
                "SELECT table_schema, table_name, table_type FROM information_schema.tables "
                "WHERE table_catalog = :catalog AND table_schema <> :provenance"
            ),
            {"catalog": catalog, "provenance": PROVENANCE_SCHEMA},
        ).tuples()
    )
    unexpected = sorted(
        f"{schema}.{name}" for schema, name, kind in relations
        if schema != "main" or kind != "BASE TABLE" or name not in OMOP_KEYS.keys() | CLASSIFICATION_TABLES
    )
    if unexpected:
        raise ValueError(f"M4-HOST-TABLES: compose requires a vocabulary-only host: {', '.join(unexpected)}.")
    names = {name for _, name, _ in relations}
    if not {"concept", "relationship"} <= names:
        raise ValueError("M4-HOST-TABLES: host vocabulary tables must be in main.")
    if "schema_registry" not in ops.tables(connection, Location(PROVENANCE_SCHEMA)):
        raise ValueError("M4-HOST-REGISTRY: the host has no drift registry to preserve.")
    return tuple(sorted(names & OMOP_KEYS.keys()))


class DuckDBBootstrap:
    def prepare(self, source: Path, destination: Path, expected_sha256: str) -> tuple[BaseHandle, str, float]:
        check_no_wal(source)
        started = perf_counter()
        copy_mode = self._copy(source, destination)
        copy_seconds = perf_counter() - started
        check_no_wal(source)
        destination.chmod(0o600)
        if sha256_file(destination) != expected_sha256:
            raise ValueError("M4-HOST-CHANGED: host file changed during composition.")
        return BaseHandle(Location("main"), in_place=True), copy_mode, copy_seconds

    @staticmethod
    def _copy(source: Path, destination: Path) -> str:
        system = platform.system()
        if system == "Darwin":
            # cp -c silently falls back to a plain copy. Use the same system
            # call directly so the build can report whether it cloned.
            clonefile = ctypes.CDLL(None).clonefile
            clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
            clonefile.restype = ctypes.c_int
            if clonefile(os.fsencode(source), os.fsencode(destination), 0) == 0:
                return "copy-on-write (clonefile)"
        elif system == "Linux":
            result = subprocess.run(
                ("cp", "--reflink=always", str(source), str(destination)), capture_output=True, check=False
            )
            if result.returncode == 0:
                return "copy-on-write (reflink)"
        destination.unlink(missing_ok=True)
        shutil.copyfile(source, destination)
        return "plain copy"
