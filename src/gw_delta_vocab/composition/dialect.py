"""DuckDB-specific attachment, catalog inspection and relation DDL."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sqlalchemy import Connection, String, literal, text
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import quoted_name
from sqlalchemy.sql.selectable import TableClause

from gw_delta_vocab.composition.plan import TableMode


@dataclass(frozen=True)
class Location:
    schema: str
    catalog: str | None = None

    def qualified_schema(self, connection: Connection) -> str | quoted_name:
        if self.catalog is None:
            return self.schema
        preparer = connection.dialect.identifier_preparer
        parts = (preparer.quote_identifier(part) for part in (self.catalog, self.schema))
        return quoted_name(".".join(parts), quote=False)


@dataclass(frozen=True)
class CatalogTable:
    columns: tuple[str, ...]
    key: tuple[str, ...] = ()
    parents: frozenset[str] = frozenset()


class DialectOps:
    @staticmethod
    def attach_read_only(connection: Connection, path: Path, alias: str) -> None:
        quoted_path = literal(str(path), type_=String()).compile(
            dialect=connection.dialect, compile_kwargs={"literal_binds": True}
        )
        identifier = connection.dialect.identifier_preparer.quote_identifier(alias)
        connection.exec_driver_sql(f"ATTACH {quoted_path} AS {identifier} (READ_ONLY)")

    @staticmethod
    def current_catalog(connection: Connection) -> str:
        return connection.execute(text("SELECT current_database()")).scalar_one()

    def tables(self, connection: Connection, location: Location) -> dict[str, CatalogTable]:
        filters = {
            "catalog": location.catalog or self.current_catalog(connection),
            "schema": location.schema,
        }
        columns = connection.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_catalog = :catalog AND table_schema = :schema "
                "ORDER BY table_name, ordinal_position"
            ),
            filters,
        )
        names: dict[str, list[str]] = {}
        for name, column in columns:
            names.setdefault(name, []).append(column)
        constraints = connection.execute(
            text(
                "SELECT table_name, constraint_type, constraint_column_names, referenced_table "
                "FROM duckdb_constraints() WHERE database_name = :catalog AND schema_name = :schema "
                "AND constraint_type IN ('PRIMARY KEY', 'FOREIGN KEY')"
            ),
            filters,
        )
        keys: dict[str, tuple[str, ...]] = {}
        parents: dict[str, set[str]] = {}
        for name, kind, key, parent in constraints:
            if kind == "PRIMARY KEY":
                keys[name] = tuple(key)
            elif parent != name:
                parents.setdefault(name, set()).add(parent)
        return {
            name: CatalogTable(tuple(fields), keys.get(name, ()), frozenset(parents.get(name, ())))
            for name, fields in names.items()
        }

    @staticmethod
    def append(connection: Connection, target: TableClause, rows: Select) -> None:
        connection.execute(target.insert().from_select(list(target.c.keys()), rows))

    @staticmethod
    def create_relation(
        connection: Connection, target: TableClause, rows: Select, mode: TableMode
    ) -> None:
        keyword: Literal["VIEW", "TABLE"] = "VIEW" if mode == "view" else "TABLE"
        qualified = connection.dialect.identifier_preparer.format_table(target)
        sql = rows.compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True})
        connection.exec_driver_sql(f"CREATE {keyword} {qualified} AS {sql}")
