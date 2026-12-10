"""Write derived ancestry and scoped host retirements to the profile copy."""

from collections.abc import Iterator
from itertools import batched

from sqlalchemy import (
    Connection,
    Integer,
    MetaData,
    Table,
    column,
    func,
    inspect,
    select,
    table,
    text,
)
from sqlalchemy.schema import Column

from gw_delta_vocab.adapters.layer_tables import BATCH_SIZE, insert_batches
from gw_delta_vocab.ancestry import Ancestry

_FIELDS = (
    "ancestor_concept_id", "descendant_concept_id",
    "min_levels_of_separation", "max_levels_of_separation",
)


def _retire(connection: Connection, concepts: Iterator[int]) -> None:
    concept = table("concept", column("concept_id", Integer), column("standard_concept"), schema="main")
    relation = table(
        "concept_relationship", column("concept_id_1", Integer),
        column("concept_id_2", Integer), column("relationship_id"), schema="main",
    )
    ancestors = table("concept_ancestor", *(column(key, Integer) for key in _FIELDS), schema="main")
    for batch in batched(concepts, BATCH_SIZE):
        connection.execute(concept.update().where(concept.c.concept_id.in_(batch)).values(standard_concept=None))
        connection.execute(relation.delete().where(
            relation.c.concept_id_1.in_(batch),
            relation.c.concept_id_1 == relation.c.concept_id_2,
            relation.c.relationship_id.in_(("Maps to", "Mapped from")),
        ))
        connection.execute(ancestors.delete().where(
            ancestors.c.ancestor_concept_id.in_(batch) | ancestors.c.descendant_concept_id.in_(batch)
        ))


def apply_ancestry(connection: Connection, ancestry: Ancestry) -> None:
    """Replace retired endpoints, and widen existing host levels for new paths."""
    if not inspect(connection).has_table("concept_ancestor", schema="main"):
        Table(
            "concept_ancestor", MetaData(schema="main"),
            *(Column(name, Integer, nullable=False, primary_key=index < 2, autoincrement=False)
              for index, name in enumerate(_FIELDS)),
        ).create(connection)
    _retire(connection, (cid for cid, _ in ancestry.retirements))
    if not ancestry.rows:
        return

    staged = Table(
        "gwdv_ancestry_stage", MetaData(), *(Column(name, Integer) for name in _FIELDS),
        prefixes=["TEMPORARY"],
    )
    staged.create(connection)
    insert_batches(connection, staged, (
        {name: getattr(row, name) for name in _FIELDS} for row in ancestry.rows
    ))
    target = table("concept_ancestor", *(column(name) for name in _FIELDS), schema="main")
    same = (
        (target.c.ancestor_concept_id == staged.c.ancestor_concept_id)
        & (target.c.descendant_concept_id == staged.c.descendant_concept_id)
    )
    connection.execute(target.update().where(same).values(
        min_levels_of_separation=func.least(target.c.min_levels_of_separation, staged.c.min_levels_of_separation),
        max_levels_of_separation=func.greatest(target.c.max_levels_of_separation, staged.c.max_levels_of_separation),
    ))
    candidates = select(*staged.c).where(~select(1).select_from(target).where(same).exists())
    connection.execute(target.insert().from_select(list(_FIELDS), candidates))
    connection.execute(text("DROP TABLE gwdv_ancestry_stage"))
