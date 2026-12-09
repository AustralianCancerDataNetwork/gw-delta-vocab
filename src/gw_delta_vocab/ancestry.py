"""Derive additive OMOP ancestry with Athena's parent-to-child orientation."""

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

from omop_alchemy.cdm.model.vocabulary import Concept, Relationship

from gw_delta_vocab.adapters.host import (
    AncestorRow,
    HostConcept,
    HostRelationship,
    HostVocabView,
)
from gw_delta_vocab.closure import (
    HierarchyBuildError,
    Paths,
    StructureRow,
    add_path,
    path_levels,
)
from gw_delta_vocab.descriptor import Descriptor, HierarchySection
from gw_delta_vocab.model import DeltaBundle, Finding, Severity


def _defines_ancestry(relationship: Relationship | HostRelationship | None) -> bool:
    if isinstance(relationship, Relationship):
        return relationship.is_ancestry_defining
    return relationship is not None and relationship.defines_ancestry


def parent_first(
    relationship_id: str,
    hierarchy: HierarchySection,
    relationships: Mapping[str, Relationship | HostRelationship],
) -> bool | None:
    """Return the orientation of a selected relationship, or None if unselected."""
    if relationship_id in hierarchy.exclude:
        return None
    relationship = relationships.get(relationship_id)
    if _defines_ancestry(relationship):
        return True
    if relationship_id not in hierarchy.extra:
        return None
    reverse = relationship.reverse_relationship_id if relationship is not None else None
    if reverse is not None and _defines_ancestry(relationships.get(reverse)):
        return False
    raise HierarchyBuildError(
        "M3-ANC-RELATIONSHIP",
        f"Hierarchy extra {relationship_id!r} requires an ancestry-defining reverse "
        f"relationship. Its reverse is {reverse or '(unknown)'!r}.",
    )


def hierarchy_directions(
    hierarchy: HierarchySection,
    relationships: Mapping[str, Relationship | HostRelationship],
) -> dict[str, bool]:
    return {
        relationship_id: direction
        for relationship_id in sorted(relationships.keys() | set(hierarchy.extra))
        if (direction := parent_first(relationship_id, hierarchy, relationships))
        is not None
    }


def _active_edges(
    bundle: DeltaBundle,
    directions: Mapping[str, bool],
) -> Iterator[tuple[int, int, int, int]]:
    for row in bundle.concept_relationship:
        if not row.is_valid:
            continue
        direction = directions.get(row.relationship_id)
        if direction is True:
            yield row.concept_id_1, row.concept_id_2, 1, 1
        elif direction is False:
            yield row.concept_id_2, row.concept_id_1, 1, 1


def _exclusion_findings(
    hierarchy: HierarchySection,
    relationships: Mapping[str, Relationship | HostRelationship],
    directions: Mapping[str, bool],
) -> Iterator[Finding]:
    for relationship_id in sorted(set(hierarchy.exclude)):
        relationship = relationships.get(relationship_id)
        if relationship is None or _defines_ancestry(relationship):
            continue
        reverse = relationship.reverse_relationship_id
        if reverse in directions:
            yield Finding(
                "M3-ANC-EXCLUDE",
                Severity.WARN,
                "descriptor",
                relationship_id,
                f"Excluding {relationship_id!r} leaves its ancestry relationship {reverse!r} selected.",
            )


def _dropped_parents(
    edges: Iterable[tuple[int, int, int, int]],
    owned: set[int],
    eligible_parents: set[int],
    foreign_concepts: frozenset[int],
) -> Iterator[Finding]:
    dropped = sorted(
        {
            (parent, child)
            for parent, child, _, _ in edges
            if child in owned and parent not in eligible_parents
        }
    )
    if dropped:
        details = ", ".join(
            f"{parent} -> {child} ({'parent is in another layer' if parent in foreign_concepts else 'parent is ineligible'})"
            for parent, child in dropped
        )
        yield Finding(
            "M3-ANC-DROPPED",
            Severity.WARN,
            "concept_ancestor",
            str(len(dropped)),
            f"Dropped hierarchy edges: {details}.",
        )


def _eligible(concept: Concept | HostConcept) -> bool:
    return concept.invalid_reason is None and concept.standard_concept in {"S", "C"}


def _shipped_paths(bundle: DeltaBundle) -> Iterator[tuple[int, int, int, int]]:
    for row in bundle.concept_ancestor or ():
        parent, child = row.ancestor_concept_id, row.descendant_concept_id
        short, long = row.min_levels_of_separation, row.max_levels_of_separation
        if parent == child and short == long == 0:
            continue
        if short < 1 or long < short or parent == child:
            raise HierarchyBuildError(
                "M3-ANC-LEVELS", f"Invalid shipped levels for {parent} -> {child}."
            )
        yield parent, child, short, long


def _ancestry_rows(
    owned: set[int], paths: Paths, inherited: Iterable[AncestorRow]
) -> tuple[AncestorRow, ...]:
    host_paths: dict[int, list[AncestorRow]] = defaultdict(list)
    for row in inherited:
        host_paths[row.descendant_concept_id].append(row)

    rows = []
    for child in owned:
        ancestors = paths.get(child, {child: (0, 0)})
        for parent, (short, long) in tuple(ancestors.items()):
            for row in host_paths.get(parent, ()):
                add_path(
                    ancestors,
                    row.ancestor_concept_id,
                    short + row.min_levels_of_separation,
                    long + row.max_levels_of_separation,
                )
        rows.extend(
            AncestorRow(parent, child, *levels) for parent, levels in ancestors.items()
        )
    return tuple(
        sorted(
            rows, key=lambda row: (row.ancestor_concept_id, row.descendant_concept_id)
        )
    )


@dataclass(frozen=True)
class Ancestry:
    rows: tuple[AncestorRow, ...]
    findings: tuple[Finding, ...] = ()

    @property
    def sha256(self) -> str:
        digest = hashlib.sha256()
        for row in self.rows:
            digest.update(
                f"{row.ancestor_concept_id},{row.descendant_concept_id},"
                f"{row.min_levels_of_separation},{row.max_levels_of_separation}\n".encode(
                    "ascii"
                )
            )
        return digest.hexdigest()


def _inherited_paths(host: HostVocabView, anchors: set[int]) -> Iterator[AncestorRow]:
    if not anchors:
        return
    inherited = host.concept_ancestors_of(anchors)
    eligible = {
        cid
        for cid, concept in host.concepts(
            {row.ancestor_concept_id for row in inherited}
        ).items()
        if _eligible(concept)
    }
    yield from (row for row in inherited if row.ancestor_concept_id in eligible)


def build_ancestry(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    host: HostVocabView,
    *,
    foreign_concepts: frozenset[int] = frozenset(),
) -> Ancestry:
    relationships = host.relationships() | {
        row.relationship_id: row for row in bundle.relationship
    }
    directions = hierarchy_directions(descriptor.hierarchy, relationships)
    edges = [*_active_edges(bundle, directions), *_shipped_paths(bundle)]
    local_ids = {concept.concept_id for concept in bundle.concept}
    host_concepts = host.concepts(local_ids | {parent for parent, _, _, _ in edges})
    owned = {
        concept.concept_id
        for concept in bundle.concept
        if _eligible(concept)
        and descriptor.in_range(concept.concept_id)
        and concept.concept_id not in host_concepts
        and concept.concept_id not in foreign_concepts
    }
    host_parents = {cid for cid, concept in host_concepts.items() if _eligible(concept)}
    eligible_parents = owned | host_parents
    active = [
        (parent, child, short, long)
        for parent, child, short, long in edges
        if child in owned and parent in eligible_parents
    ]
    anchors = {parent for parent, _, _, _ in active} & host_parents
    paths = path_levels(active, cycle="M3-ANC-CYCLE")
    findings = (
        *_dropped_parents(edges, owned, eligible_parents, foreign_concepts),
        *_exclusion_findings(descriptor.hierarchy, relationships, directions),
    )
    return Ancestry(
        _ancestry_rows(owned, paths, _inherited_paths(host, anchors)), findings
    )


def orphan_finding(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    ancestry: Ancestry,
    structure: tuple[StructureRow, ...],
) -> Finding | None:
    self_ids = {
        row.descendant_concept_id
        for row in ancestry.rows
        if row.ancestor_concept_id == row.descendant_concept_id
    }
    connected = {
        row.descendant_concept_id
        for row in ancestry.rows
        if row.ancestor_concept_id != row.descendant_concept_id
    }
    for row in structure:
        connected.update((row.whole_concept_id, row.part_concept_id))
    orphan_ids = self_ids - connected
    count = sum(
        concept.standard_concept == "S" and concept.concept_id in orphan_ids
        for concept in bundle.concept
    )
    if not count:
        return None
    severity = (
        Severity.WARN
        if {"tree", "grafted"}.intersection(descriptor.hierarchy.modes)
        else Severity.INFO
    )
    return Finding(
        "B-LINT-ORPHAN",
        severity,
        "concept_ancestor",
        str(count),
        f"{count} standard layer concepts have only self ancestry and no declared structure paths.",
    )
