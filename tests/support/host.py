"""Seed an original, small vocabulary using the OMOP table definitions."""

from datetime import date

from omop_alchemy.cdm.model.vocabulary import Source_To_Concept_Map
from sqlalchemy import MetaData, create_engine
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from gw_delta_vocab.adapters.layer_tables import OMOP_TABLES, _omop_table

START = date(2020, 1, 1)
END = date(2099, 12, 31)
HOST_VOCABULARY = "HOST"
HOST_PARENT, HOST_CHILD, HOST_LEAF = 701, 702, 703
RETIRED, LANGUAGE, VOCABULARY_METADATA = 704, 705, 706
SCORE, FINDING, METHOD = 710, 711, 712

# Standard relationship identifiers retain their OMOP meanings. Every concept,
# usage example and ancestor row is invented specifically for these tests.
RELATIONSHIP_PAIRS = (
    ("Is a", "Subsumes"),
    ("Maps to", "Mapped from"),
    ("Has property", "Property of"),
    ("Has component", "Component of"),
    ("Has method", "Method of"),
    ("Concept replaced by", "Concept replaces"),
)


def host_concept(cid, *, standard="S", invalid=None, name=None, cls="Survey", vocabulary=HOST_VOCABULARY):
    return {
        "concept_id": cid, "concept_name": name or f"Host concept {cid}", "domain_id": "Observation",
        "vocabulary_id": vocabulary, "concept_class_id": cls, "standard_concept": standard,
        "invalid_reason": invalid, "concept_code": str(cid), "valid_start_date": START, "valid_end_date": END,
    }


def relationship(first, second, rid):
    return {
        "concept_id_1": first, "concept_id_2": second, "relationship_id": rid,
        "valid_start_date": START, "valid_end_date": END, "invalid_reason": None,
    }


def _namespaces():
    return {
        "vocabulary": [
            {
                "vocabulary_id": name, "vocabulary_name": name, "vocabulary_reference": "",
                "vocabulary_version": "Synthetic host 1.0" if name == "None" else None,
                "vocabulary_concept_id": VOCABULARY_METADATA if name == "None" else 0,
            }
            for name in ("None", HOST_VOCABULARY, "Vocabulary", "Concept Class", "Relationship", "Domain")
        ],
        "concept_class": [
            {"concept_class_id": name, "concept_class_name": name, "concept_class_concept_id": 0}
            for name in ("Survey", "Attribute", "Person", "Language", "Vocabulary", "Concept Class", "Relationship", "Domain")
        ],
        "domain": [
            {"domain_id": name, "domain_name": name, "domain_concept_id": 0}
            for name in ("Observation", "Metadata")
        ],
        "relationship": [
            {
                "relationship_id": rid, "relationship_name": rid, "reverse_relationship_id": reverse,
                "is_hierarchical": "1" if rid in {"Is a", "Subsumes"} else "0",
                "defines_ancestry": "1" if rid == "Subsumes" else "0", "relationship_concept_id": 0,
            }
            for first, second in RELATIONSHIP_PAIRS
            for rid, reverse in ((first, second), (second, first))
        ],
    }


def create_host(path, *, extra_concepts=(), ancestor_rows=None):
    metadata = MetaData(schema="main")
    tables = {
        model.__tablename__: _omop_table(metadata, model.__table__)
        for model in (*OMOP_TABLES, Source_To_Concept_Map)
    }
    concepts = [
        host_concept(HOST_PARENT),
        host_concept(HOST_CHILD),
        host_concept(HOST_LEAF),
        host_concept(RETIRED, standard=None, invalid="D"),
        host_concept(LANGUAGE, standard=None, name="Fixture language", cls="Language"),
        host_concept(VOCABULARY_METADATA, standard=None, cls="Vocabulary", vocabulary="Vocabulary")
        | {"domain_id": "Metadata"},
        host_concept(SCORE, standard=None, name="Example score property", cls="Attribute"),
        host_concept(FINDING, name="Sample observation"),
        host_concept(METHOD, standard=None, name="Example method", cls="Attribute"),
        *extra_concepts,
    ]
    segment_rows = [
        (HOST_PARENT, HOST_CHILD, 1, 1), (HOST_CHILD, HOST_LEAF, 1, 1),
        (HOST_PARENT, HOST_LEAF, 2, 2),
    ] if ancestor_rows is None else ancestor_rows
    ancestor_fields = (
        "ancestor_concept_id", "descendant_concept_id",
        "min_levels_of_separation", "max_levels_of_separation",
    )
    ancestors = [dict(zip(ancestor_fields, row, strict=True)) for row in segment_rows]
    edges = [
        relationship(HOST_PARENT, SCORE, "Has property"),
        relationship(SCORE, HOST_PARENT, "Property of"),
        relationship(HOST_PARENT, METHOD, "Has method"),
        relationship(METHOD, HOST_PARENT, "Method of"),
        relationship(HOST_PARENT, HOST_CHILD, "Subsumes"),
        relationship(HOST_CHILD, HOST_PARENT, "Is a"),
        relationship(HOST_CHILD, HOST_LEAF, "Subsumes"),
        relationship(HOST_LEAF, HOST_CHILD, "Is a"),
    ]
    for cid in (HOST_PARENT, HOST_CHILD, HOST_LEAF, FINDING):
        edges.extend((relationship(cid, cid, "Maps to"), relationship(cid, cid, "Mapped from")))

    engine = create_engine(URL.create("duckdb", database=str(path)), poolclass=NullPool)
    try:
        with engine.begin() as connection:
            metadata.create_all(connection)
            for name, rows in _namespaces().items():
                connection.execute(tables[name].insert(), rows)
            connection.execute(tables["concept"].insert(), concepts)
            connection.execute(tables["concept_relationship"].insert(), edges)
            if ancestors:
                connection.execute(tables["concept_ancestor"].insert(), ancestors)
    finally:
        engine.dispose()
