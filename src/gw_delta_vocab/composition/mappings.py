"""Materialize OMOP self mappings in the composed profile."""

from omop_alchemy.cdm.model.vocabulary import Concept, Concept_Relationship
from sqlalchemy import Connection, column, delete, func, insert, literal, select, table


def add_self_mappings(connection: Connection) -> int:
    """Insert missing Maps to and Mapped from rows for valid layer standards."""
    connection = connection.execution_options(schema_translate_map={"vocab": "main", "primary": "main"})
    layer = table("concept_layer", column("concept_id"), schema="main")
    eligible = (
        select(Concept.concept_id, Concept.valid_start_date, Concept.valid_end_date)
        .join(layer, Concept.concept_id == layer.c.concept_id)
        .where(Concept.is_standard_expr(), Concept.is_valid_expr())
        .subquery()
    )
    relationship = Concept_Relationship
    connection.execute(
        delete(relationship).where(
            relationship.concept_id_1 == relationship.concept_id_2,
            relationship.concept_id_1.in_(select(eligible.c.concept_id)),
            relationship.relationship_id.in_(("Maps to", "Mapped from")),
            ~relationship.is_valid_expr(),
        )
    )
    fields = ["concept_id_1", "concept_id_2", "relationship_id", "valid_start_date", "valid_end_date", "invalid_reason"]
    count = 0
    for kind in ("Maps to", "Mapped from"):
        exists = select(1).select_from(relationship).where(
            relationship.concept_id_1 == eligible.c.concept_id,
            relationship.concept_id_2 == eligible.c.concept_id,
            relationship.relationship_id == kind,
        ).exists()
        missing = select(
            eligible.c.concept_id, eligible.c.concept_id, literal(kind),
            eligible.c.valid_start_date, eligible.c.valid_end_date, literal(None),
        ).where(~exists)
        size = connection.scalar(select(func.count()).select_from(missing.subquery())) or 0
        if size:
            connection.execute(insert(relationship).from_select(fields, missing))
            count += size
    return count


def apply_remapped_relationships(connection: Connection, remaps: tuple[tuple[int, int, int], ...]) -> None:
    """Repoint the Is a and Subsumes rows that produced remapped ancestry."""
    if not remaps:
        return
    from sqlalchemy import Column, Integer, MetaData, Table

    from gw_delta_vocab.adapters.layer_tables import insert_batches

    stage = Table(
        "gwdv_parent_remap", MetaData(),
        Column("child", Integer), Column("old_parent", Integer), Column("new_parent", Integer),
        prefixes=["TEMPORARY"],
    )
    stage.create(connection)
    insert_batches(connection, stage, (
        {"child": child, "old_parent": old, "new_parent": new} for child, old, new in remaps
    ))
    connection.exec_driver_sql("""
        INSERT INTO main.concept_relationship (
            concept_id_1, concept_id_2, relationship_id, valid_start_date, valid_end_date, invalid_reason
        )
        WITH rewrites AS (
            SELECT DISTINCT
                CASE WHEN r.relationship_id = 'Is a' THEN m.child ELSE m.new_parent END AS first,
                CASE WHEN r.relationship_id = 'Is a' THEN m.new_parent ELSE m.child END AS second,
                r.relationship_id, r.valid_start_date, r.valid_end_date, r.invalid_reason
            FROM main.concept_relationship r
            JOIN gwdv_parent_remap m ON
              (r.relationship_id = 'Is a' AND r.concept_id_1 = m.child AND r.concept_id_2 = m.old_parent)
              OR (r.relationship_id = 'Subsumes' AND r.concept_id_1 = m.old_parent AND r.concept_id_2 = m.child)
            WHERE nullif(trim(r.invalid_reason), '') IS NULL
        )
        SELECT first, second, relationship_id, min(valid_start_date), max(valid_end_date), NULL
        FROM rewrites w
        WHERE NOT EXISTS (
            SELECT 1 FROM main.concept_relationship r
            WHERE r.concept_id_1 = w.first AND r.concept_id_2 = w.second AND r.relationship_id = w.relationship_id
        )
        GROUP BY first, second, relationship_id
    """)
    connection.exec_driver_sql("""
        DELETE FROM main.concept_relationship r
        USING gwdv_parent_remap m
        WHERE (
            (r.relationship_id = 'Is a' AND r.concept_id_1 = m.child AND r.concept_id_2 = m.old_parent)
            OR (r.relationship_id = 'Subsumes' AND r.concept_id_1 = m.old_parent AND r.concept_id_2 = m.child)
        ) AND nullif(trim(r.invalid_reason), '') IS NULL
    """)
    stage.drop(connection)
