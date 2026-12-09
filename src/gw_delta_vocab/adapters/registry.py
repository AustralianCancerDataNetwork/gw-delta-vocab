"""Read the plugin-owned layer database."""

from dataclasses import dataclass

from oa_configurator import ResolvedCDMDatabase
from sqlalchemy import column, inspect, select, table
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError


class LayerRegistryUnavailable(Exception):
    """The configured layer registry could not be read."""


@dataclass(frozen=True)
class LayerRegistry:
    database: ResolvedCDMDatabase
    state_schema: str

    def installed_layers(self) -> tuple[str, ...]:
        """Read installed layer IDs and versions without creating a registry."""
        target = self.database.connection
        if target.dialect_name != "duckdb" or make_url(target.url).database in (
            None,
            "",
            ":memory:",
        ):
            raise LayerRegistryUnavailable("The layer database must be a DuckDB file.")

        registry = table(
            "layer",
            column("layer_id"),
            column("version"),
            column("status"),
            schema=self.state_schema,
        )
        try:
            engine = target.create_engine(connect_args={"read_only": True})
            try:
                with engine.connect() as connection:
                    if not inspect(connection).has_table(registry.name, schema=registry.schema):
                        return ()
                    statement = (
                        select(registry.c.layer_id, registry.c.version)
                        .where(registry.c.status == "installed")
                        .order_by(registry.c.layer_id, registry.c.version)
                    )
                    return tuple(
                        f"{layer_id}@{version}"
                        for layer_id, version in connection.execute(statement)
                    )
            finally:
                engine.dispose()
        except (OSError, SQLAlchemyError) as exc:
            raise LayerRegistryUnavailable("The layer database could not be read.") from exc
