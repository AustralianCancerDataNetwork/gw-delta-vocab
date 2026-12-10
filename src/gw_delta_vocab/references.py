"""Concept references carried by the stored OMOP release tables."""

from gw_delta_vocab.model import DeltaBundle

_REFERENCE_FIELDS = {
    "concept_relationship": ("concept_id_1", "concept_id_2"),
    "concept_ancestor": ("ancestor_concept_id", "descendant_concept_id"),
    "concept_synonym": ("concept_id", "language_concept_id"),
    "vocabulary": ("vocabulary_concept_id",),
    "concept_class": ("concept_class_concept_id",),
    "domain": ("domain_concept_id",),
    "relationship": ("relationship_concept_id",),
    "drug_strength": (
        "drug_concept_id", "ingredient_concept_id", "amount_unit_concept_id",
        "numerator_unit_concept_id", "denominator_unit_concept_id",
    ),
}


def reference_ids(bundle: DeltaBundle) -> dict[tuple[str, str], set[int]]:
    """Group distinct concept IDs by table and column."""
    return {
        (table, column): {
            cid for row in getattr(bundle, table) or ()
            if (cid := getattr(row, column)) is not None
        }
        for table, fields in _REFERENCE_FIELDS.items()
        for column in fields
    }
