"""Append or render the plan's vocabulary tables through SQLAlchemy Core."""

from collections.abc import Sequence
from graphlib import CycleError, TopologicalSorter
from typing import cast

from groundworkers.plugins import GroundworkersError
from sqlalchemy import (
    Connection,
    Table,
    and_,
    column,
    or_,
    select,
    table,
)
from sqlalchemy.sql import FromClause, Select
from sqlalchemy.sql.selectable import TableClause

from gw_delta_vocab.adapters.layer_tables import HOST_ONLY_TABLES, OMOP_TABLES
from gw_delta_vocab.composition.catalog import CatalogTable, DuckDBCatalog, Location
from gw_delta_vocab.composition.plan import CompositionPlan, TableRecipe
from gw_delta_vocab.model import Finding, Severity

OMOP_KEYS = {
    definition.name: tuple(column.name for column in definition.primary_key)
    for definition in (cast(Table, model.__table__) for model in (*OMOP_TABLES, *HOST_ONLY_TABLES))
}
OMOP_KEYS["source_to_concept_map"] += ("target_concept_id",)


class ProfileOverrideError(ValueError):
    def __init__(self, table_name: str, key: tuple) -> None:
        self.finding = Finding(
            "PROFILE_KEY_CONFLICT", Severity.ERROR, table_name, str(key),
            "The profile already has this key with different values.",
        )
        super().__init__(f"{self.finding.code} {table_name}:{key}: {self.finding.message}")


def vocabulary_relation(
    connection: Connection, name: str, columns: Sequence[str], location: Location
) -> TableClause:
    return table(name, *(column(field) for field in columns), schema=location.qualified_schema(connection))


def _new_rows(
    connection: Connection, candidate: TableClause, previous: FromClause, key: Sequence[str]
) -> Select:
    matched_key = and_(*(candidate.c[name].is_not_distinct_from(previous.c[name]) for name in key))
    changed = [field.is_distinct_from(previous.c[field.name]) for field in candidate.c if field.name not in key]
    if changed:
        conflict = (
            select(*(candidate.c[name] for name in key))
            .select_from(candidate.join(previous, matched_key))
            .where(or_(*changed))
            .limit(1)
        )
        match = connection.execute(conflict).first()
        if match is not None:
            raise ProfileOverrideError(candidate.name, tuple(match))
    return select(candidate).where(~select(1).select_from(previous).where(matched_key).exists())


def _ordered_tables(
    recipes: Sequence[TableRecipe], definitions: dict[str, CatalogTable]
) -> tuple[str, ...]:
    selected = {recipe.table for recipe in recipes}
    dependencies = {
        recipe.table: sorted(definitions[recipe.table].parents & selected)
        for recipe in recipes
    }
    try:
        return tuple(TopologicalSorter(dependencies).static_order())
    except CycleError as exc:
        raise GroundworkersError("INVALID_INPUT", f"cannot append with the host's foreign keys: {exc.args[1]}", target="profile") from exc


class Executor:
    def __init__(self, ops: DuckDBCatalog) -> None:
        self.ops = ops

    def execute(
        self,
        connection: Connection,
        plan: CompositionPlan,
        target: Location,
        layers: dict[str, Location],
    ) -> None:
        locations = {"base": target, **layers}
        catalogs = {name: self.ops.tables(connection, loc) for name, loc in locations.items()}
        recipes = {recipe.table: recipe for recipe in plan.tables}
        for name in _ordered_tables(plan.tables, catalogs["base"]):
            self._execute_table(connection, recipes[name], target, locations, catalogs)

    def _execute_table(
        self,
        connection: Connection,
        recipe: TableRecipe,
        target: Location,
        locations: dict[str, Location],
        catalogs: dict[str, dict[str, CatalogTable]],
    ) -> None:
        name = recipe.table
        definition = catalogs["base"][name]
        fields = definition.columns
        key = OMOP_KEYS[name] or definition.key
        destination = vocabulary_relation(connection, name, fields, target)
        sources = tuple(
            vocabulary_relation(connection, name, fields, locations[source])
            for source in recipe.sources[1:]
            if _has_columns(name, source, fields, catalogs[source])
        )
        for candidate in sources:
            self.ops.append(connection, destination, _new_rows(connection, candidate, destination, key))


def _has_columns(
    table_name: str, source: str, columns: tuple[str, ...], catalog: dict[str, CatalogTable],
) -> bool:
    definition = catalog.get(table_name)
    if definition is None:
        return False
    if set(definition.columns) != set(columns):
        raise GroundworkersError("INVALID_INPUT", f"{source}.{table_name} differs from the host column set.", target="profile")
    return True
