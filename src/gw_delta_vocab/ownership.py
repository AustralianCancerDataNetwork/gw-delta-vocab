"""Identify locally owned and hierarchy-eligible OMOP concepts."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from omop_alchemy.cdm.model.vocabulary import Concept

from gw_delta_vocab.descriptor import Descriptor
from gw_delta_vocab.model import DeltaBundle


def is_hierarchy_concept(concept: Concept) -> bool:
    """OMOP ancestry supports valid standard and classification concepts."""
    return concept.is_valid and (concept.is_standard or concept.is_classification)


@dataclass(frozen=True)
class Ownership:
    new: frozenset[int]
    in_range: frozenset[int]
    eligible: frozenset[int]
    metadata: frozenset[int]

    @classmethod
    def index(
        cls,
        bundle: DeltaBundle,
        descriptor: Descriptor,
        concepts: Mapping[int, Concept],
        external_ids: Collection[int],
    ) -> "Ownership":
        metadata = frozenset(
            row_id
            for values in (
                (row.vocabulary_concept_id for row in bundle.vocabulary),
                (row.concept_class_concept_id for row in bundle.concept_class),
                (row.relationship_concept_id for row in bundle.relationship),
                (row.domain_concept_id for row in bundle.domain),
            )
            for row_id in values
        )
        new = frozenset(concepts.keys() - external_ids)
        in_range = frozenset(cid for cid in new if descriptor.in_range(cid))
        eligible = frozenset(
            cid for cid in in_range - metadata if is_hierarchy_concept(concepts[cid])
        )
        return cls(new, in_range, eligible, metadata)
