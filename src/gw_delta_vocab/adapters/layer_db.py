"""DuckDB file handling and ownership checks for the out-of-process layer store."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Connection, column, create_engine, select, table
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool


class LayerStoreError(ValueError):
    """A layer database cannot be used safely."""


class LayerConnectionError(LayerStoreError):
    """An operation on the layer database failed through SQLAlchemy."""


def duckdb_file(url: str | URL) -> Path | None:
    parsed = make_url(url)
    database = parsed.database
    if parsed.get_backend_name() != "duckdb" or not database or database == ":memory:":
        return None
    return Path(database).resolve()


def validate_target(
    url: URL, protected_files: Iterable[Path], schemas: Iterable[str]
) -> Path:
    """Resolve the file before comparing it with host endpoints or treating it as owned."""
    path = duckdb_file(url)
    if path is None:
        raise LayerStoreError("layer_db must reference a DuckDB file.")
    for protected in protected_files:
        if path == protected or (
            path.exists() and protected.exists() and path.samefile(protected)
        ):
            raise LayerStoreError(
                "layer_db must be separate from the host CDM, vocab and vector files."
            )
    check_catalog_name(path, schemas)
    return path


def check_catalog_name(path: Path, schemas: Iterable[str]) -> None:
    catalog = path.name.split(".", 1)[0].casefold()
    if any(catalog == name.casefold() for name in schemas):
        raise LayerStoreError(
            "The layer_db filename stem matches a schema name. Choose another file."
        )


def check_database_ownership(connection: Connection, path: Path) -> None:
    """Allow empty databases and tables in plugin-owned schemas."""
    tables = table("tables", column("table_schema"), schema="information_schema")
    populated = connection.scalars(select(tables.c.table_schema).distinct())
    if any(not schema.startswith("gwdv_") for schema in populated):
        raise LayerStoreError(
            "layer_db holds tables outside gwdv_* schemas. Choose another file."
        )
    schemata = table("schemata", column("schema_name"), schema="information_schema")
    check_catalog_name(path, connection.scalars(select(schemata.c.schema_name)))


@contextmanager
def layer_connection(url: URL, *, read_only: bool) -> Iterator[Connection]:
    engine = create_engine(
        url, connect_args={"read_only": read_only}, poolclass=NullPool
    )
    try:
        with engine.begin() as connection:
            yield connection
    except SQLAlchemyError as exc:
        raise LayerConnectionError(
            "The layer database operation failed. Check the file, schema and concurrent use."
        ) from exc
    finally:
        engine.dispose()
