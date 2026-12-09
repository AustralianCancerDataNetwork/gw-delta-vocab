"""Append or render the plan's vocabulary tables through SQLAlchemy Core."""

from collections.abc import Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import cast

from sqlalchemy import (
    Column,
    Connection,
    Index,
    MetaData,
    Table,
    and_,
    column,
    or_,
    select,
    table,
    union_all,
)
from sqlalchemy.sql import FromClause, Select
from sqlalchemy.sql.selectable import TableClause

from gw_delta_vocab.adapters.layer_tables import HOST_ONLY_TABLES, OMOP_TABLES
from gw_delta_vocab.composition.dialect import CatalogTable, DialectOps, Location
from gw_delta_vocab.composition.plan import CompositionPlan, TableRecipe
from gw_delta_vocab.model import Finding, Severity

OMOP_KEYS = {
    definition.name: tuple(column.name for column in definition.primary_key)
    for definition in (cast(Table, model.__table__) for model in (*OMOP_TABLES, *HOST_ONLY_TABLES))
}
OMOP_KEYS["source_to_concept_map"] += ("target_concept_id",)


@dataclass(frozen=True)
class BaseHandle:
    location: Location
    in_place: bool


class ProfileOverrideError(ValueError):
    def __init__(self, table_name: str, key: tuple) -> None:
        self.finding = Finding(
            "M4-OVERRIDE", Severity.ERROR, table_name, str(key),
            "The key already exists with different values. M4 cannot apply overrides.",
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
        raise ValueError(f"M4-FK-CYCLE: cannot append with the host's foreign keys: {exc.args[1]}") from exc


class Executor:
    def __init__(self, ops: DialectOps) -> None:
        self.ops = ops

    def execute(
        self,
        connection: Connection,
        plan: CompositionPlan,
        base: BaseHandle,
        target: Location,
        layers: dict[str, Location],
    ) -> None:
        locations = {"base": base.location, **layers}
        catalogs = {name: self.ops.tables(connection, loc) for name, loc in locations.items()}
        recipes = {recipe.table: recipe for recipe in plan.tables}
        for name in _ordered_tables(plan.tables, catalogs["base"]):
            self._execute_table(connection, recipes[name], base, target, locations, catalogs)

    def _execute_table(
        self,
        connection: Connection,
        recipe: TableRecipe,
        base: BaseHandle,
        target: Location,
        locations: dict[str, Location],
        catalogs: dict[str, dict[str, CatalogTable]],
    ) -> None:
        name = recipe.table
        definition = catalogs["base"][name]
        fields = definition.columns
        key = definition.key or OMOP_KEYS[name]
        destination = vocabulary_relation(connection, name, fields, target)
        if base.in_place and recipe.mode != "materialise":
            raise ValueError(f"M4-MODE: {name} must be materialised in place.")
        if recipe.column_transforms:
            raise ValueError(f"M4-ROLE: column transforms are unavailable for {name}.")

        sources = tuple(
            vocabulary_relation(connection, name, fields, locations[source])
            for source in recipe.sources[1:]
            if _has_columns(name, source, fields, catalogs[source])
        )
        if base.in_place:
            for candidate in sources:
                self.ops.append(connection, destination, _new_rows(connection, candidate, destination, key))
        else:
            base_table = vocabulary_relation(connection, name, fields, base.location)
            rows = select(base_table)
            for candidate in sources:
                previous = rows.subquery()
                rows = select(union_all(rows, _new_rows(connection, candidate, previous, key)).subquery())
            self.ops.create_relation(connection, destination, rows, recipe.mode)

        if recipe.mode == "materialise":
            for fields in recipe.indexes:
                index_table = Table(
                    name, MetaData(), *(Column(field) for field in fields), schema=target.schema
                )
                Index(f"ix_{name}_{'_'.join(fields)}", *index_table.c).create(connection)


def _has_columns(
    table_name: str, source: str, columns: tuple[str, ...], catalog: dict[str, CatalogTable],
) -> bool:
    definition = catalog.get(table_name)
    if definition is None:
        return False
    if set(definition.columns) != set(columns):
        raise ValueError(f"M4-COLUMNS: {source}.{table_name} differs from the host column set.")
    return True
