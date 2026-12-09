"""Build records in the profile directory, independent of the read-only layer store."""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Column, DateTime, MetaData, String, Table, inspect, select
from sqlalchemy.engine import URL
from sqlalchemy.schema import CreateSchema

from gw_delta_vocab.adapters.layer_db import check_database_ownership, layer_connection
from gw_delta_vocab.composition.plan import ProfileTarget
from gw_delta_vocab.lock import VocabularyLock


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
    def locked_directory(self) -> Iterator[None]:
        """Serialize publication by independent compose processes without touching a lock file."""
        self.directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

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

    def record(self, target: ProfileTarget, lock: VocabularyLock) -> None:
        table = self.table()
        existed = self.path.exists()
        try:
            with layer_connection(URL.create("duckdb", database=str(self.path)), read_only=False) as connection:
                check_database_ownership(connection, self.path)
                connection.execute(CreateSchema(self.schema, if_not_exists=True))
                table.create(connection, checkfirst=True)
                connection.execute(
                    table.insert().values(
                        profile=target.profile, profile_hash=target.profile_hash, path=str(target.path),
                        lock_sha256=lock.sha256, host_vocab_version=lock.host.vocabulary_version,
                        status="built", built_at=datetime.now(UTC),
                    )
                )
        except BaseException:
            if not existed:
                self.path.unlink(missing_ok=True)
            raise
