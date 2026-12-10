"""Build records in the profile directory, independent of the read-only layer store."""

import logging
import re
from collections.abc import Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

import portalocker
from groundworkers.plugins import GroundworkersError
from sqlalchemy import Column, DateTime, MetaData, String, Table, inspect, select
from sqlalchemy.engine import URL
from sqlalchemy.schema import CreateSchema

from gw_delta_vocab.adapters.layer_db import (
    LayerConnectionError,
    check_database_ownership,
    layer_connection,
)
from gw_delta_vocab.composition.plan import ProfileTarget
from gw_delta_vocab.lock import VocabularyLock

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildRecord:
    profile: str
    profile_hash: str
    path: str
    lock_sha256: str
    host_vocab_version: str
    status: str
    built_at: datetime


@dataclass(frozen=True)
class ProfileRegistry:
    directory: Path
    schema: str

    @property
    def path(self) -> Path:
        return self.directory / "profile_builds.duckdb"

    def table(self) -> Table:
        return Table(
            "profile_build", MetaData(schema=self.schema),
            Column("profile", String, primary_key=True),
            Column("profile_hash", String(64), primary_key=True),
            Column("path", String, nullable=False),
            Column("lock_sha256", String(64), nullable=False),
            Column("host_vocab_version", String, nullable=False),
            Column("status", String, nullable=False),
            Column("built_at", DateTime(timezone=True), nullable=False),
        )

    @contextmanager
    def locked_directory(self) -> Generator[None]:
        """Serialize builds and pruning across operating systems."""
        self.directory.mkdir(parents=True, exist_ok=True)
        lock_path = self.directory / ".gwdv-compose.lock"
        if lock_path.is_symlink() or (lock_path.exists() and lock_path.stat().st_nlink != 1):
            raise GroundworkersError("INVALID_INPUT", "Unsafe profile directory lock file.", target=str(lock_path))
        flags = portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING
        lock = portalocker.Lock(lock_path, "a", timeout=0, flags=flags)
        try:
            lock.acquire()
        except portalocker.exceptions.AlreadyLocked:
            logger.warning("Waiting for another compose in %s", self.directory)
            lock = portalocker.Lock(lock_path, "a", flags=portalocker.LockFlags.EXCLUSIVE)
            lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def remove(self, digest: str) -> None:
        if not self.path.exists():
            return
        table = self.table()
        with layer_connection(URL.create("duckdb", database=str(self.path)), read_only=False) as connection:
            check_database_ownership(connection, self.path)
            connection.execute(table.delete().where(table.c.profile_hash == digest))

    def records(self, profile_hash: str | None = None) -> tuple[BuildRecord, ...]:
        if not self.path.exists():
            return ()
        table = self.table()
        statement = select(table).order_by(table.c.profile, table.c.built_at, table.c.profile_hash)
        if profile_hash is not None:
            statement = statement.where(table.c.profile_hash == profile_hash)
        with layer_connection(URL.create("duckdb", database=str(self.path)), read_only=True) as connection:
            check_database_ownership(connection, self.path)
            if not inspect(connection).has_table(table.name, schema=self.schema):
                return ()
            return tuple(BuildRecord(**row) for row in connection.execute(statement).mappings())


#: Files a build owns in the profile directory: ``gwdv_p_<profile>__<hash16><suffix>``.
_PROFILE_FILE = re.compile(r"gwdv_p_[a-z][a-z0-9_-]{0,39}__(?P<short>[a-f0-9]{16})(\.duckdb|\.vocab\.lock\.json|\.vectors\.duckdb)")


def owned_profile_path(registry: ProfileRegistry, record: BuildRecord) -> Path:
    """Resolve a record's profile file inside the current profile directory.

    Records keep the file name only, so a profile directory can be moved or copied.
    """
    profile = re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", record.profile)
    digest = re.fullmatch(r"[a-f0-9]{64}", record.profile_hash)
    file = registry.directory / f"gwdv_p_{record.profile}__{record.profile_hash[:16]}.duckdb"
    lock = file.with_suffix(".vocab.lock.json")
    if profile is None or digest is None or Path(record.path).name != file.name or file.is_symlink() or lock.is_symlink():
        raise GroundworkersError("INVALID_INPUT", "Profile record refers to an unsafe file.", target=record.path)
    return file


def unrecorded_files(registry: ProfileRegistry, short_hashes: Collection[str]) -> tuple[Path, ...]:
    """List build files in the profile directory whose hash has no record."""
    if not registry.directory.is_dir():
        return ()
    return tuple(sorted(
        path for path in registry.directory.iterdir()
        if (match := _PROFILE_FILE.fullmatch(path.name)) is not None
        and match["short"] not in short_hashes
        and not path.is_symlink() and path.is_file()
    ))


def record_profile(registry: ProfileRegistry, target: ProfileTarget, lock: VocabularyLock, *, status: str = "built") -> None:
    """Set the publication state, retrying bounded transient DuckDB locks."""
    failures = 0
    while True:
        try:
            _record(registry, target, lock, status)
            return
        except LayerConnectionError as exc:
            failures += 1
            if exc.code != "BACKEND_UNAVAIL" or failures >= 4:
                raise
            sleep(0.05 * 2 ** (failures - 1))


def _record(registry: ProfileRegistry, target: ProfileTarget, lock: VocabularyLock, status: str) -> None:
    table = registry.table()
    with layer_connection(URL.create("duckdb", database=str(registry.path)), read_only=False) as connection:
        check_database_ownership(connection, registry.path)
        connection.execute(CreateSchema(registry.schema, if_not_exists=True))
        table.create(connection, checkfirst=True)
        values = {
            "profile": target.profile, "profile_hash": target.profile_hash, "path": target.path.name,
            "lock_sha256": lock.sha256, "host_vocab_version": lock.host.vocabulary_version,
            "status": status, "built_at": datetime.now(UTC),
        }
        same = (table.c.profile == target.profile) & (table.c.profile_hash == target.profile_hash)
        if connection.scalar(select(table.c.profile_hash).where(same)) is None:
            connection.execute(table.insert().values(**values))
        else:
            connection.execute(table.update().where(same).values(**values))


def recover_profile(registry: ProfileRegistry, target: ProfileTarget, lock: VocabularyLock, *, rebuild: bool) -> None:
    """Remove a matching interrupted build, a record with missing files, or files with no record."""
    records = registry.records(target.profile_hash)
    if rebuild and not records:
        for path in unrecorded_files(registry, ()):
            if path.name.startswith(target.path.stem):
                logger.info("Removing unrecorded profile file %s", path.name)
                path.unlink()
    for record in records:
        if record.lock_sha256 != lock.sha256:
            continue
        file = owned_profile_path(registry, record)
        sidecar = file.with_suffix(".vocab.lock.json")
        vector = file.with_suffix(".vectors.duckdb")
        if vector.is_symlink():
            raise GroundworkersError("INVALID_INPUT", "Profile vector file is a symbolic link.", target=str(vector))
        incomplete = not (file.is_file() and sidecar.is_file()) or (lock.vector and not vector.is_file())
        if record.status == "publishing" or (rebuild and incomplete):
            file.unlink(missing_ok=True)
            sidecar.unlink(missing_ok=True)
            vector.unlink(missing_ok=True)
            registry.remove(record.profile_hash)


def prune_profiles(registry: ProfileRegistry, *, serve_path: Path | None, keep: int) -> tuple[BuildRecord, ...]:
    """Keep the served build plus the newest requested number of completed builds."""
    from gw_delta_vocab.serving import served_hash

    with registry.locked_directory():
        served = served_hash(serve_path)
        if serve_path is not None and (serve_path.exists() or serve_path.is_symlink()) and served is None:
            raise GroundworkersError(
                "INVALID_INPUT", "The serving config cannot be verified before pruning.",
                target=str(serve_path),
            )
        records = sorted(registry.records(), key=lambda row: (row.built_at, row.profile_hash), reverse=True)
        kept = {
            row.profile_hash for row in [
                row for row in records
                if row.profile_hash != served and row.status == "built"
                and owned_profile_path(registry, row).is_file()
                and owned_profile_path(registry, row).with_suffix(".vocab.lock.json").is_file()
            ][:keep]
        }
        removed = []
        for row in records:
            if row.profile_hash == served or row.profile_hash in kept:
                continue
            file = owned_profile_path(registry, row)
            file.unlink(missing_ok=True)
            file.with_suffix(".vocab.lock.json").unlink(missing_ok=True)
            file.with_suffix(".vectors.duckdb").unlink(missing_ok=True)
            registry.remove(row.profile_hash)
            removed.append(row)
        known = {row.profile_hash[:16] for row in records} | ({served[:16]} if served else set())
        for path in unrecorded_files(registry, known):
            logger.info("Removing unrecorded profile file %s", path.name)
            path.unlink()
        return tuple(removed)
