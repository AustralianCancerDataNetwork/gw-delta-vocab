"""Derive OMOP ancestry for all selected layers against the current host."""

import hashlib
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from omop_alchemy.cdm.model.vocabulary import Concept, Concept_Ancestor, Relationship

from gw_delta_vocab.adapters.host import HostVocabulary
from gw_delta_vocab.closure import (
    Edge,
    HierarchyBuildError,
    Paths,
    add_path,
    marked_path_levels,
    structure_endpoints,
)
from gw_delta_vocab.descriptor import Descriptor, HierarchySection
from gw_delta_vocab.model import DeltaBundle, Finding, Severity
from gw_delta_vocab.ownership import Ownership, is_hierarchy_concept
from gw_delta_vocab.supersession import check_supersession


def parent_first(
    relationship_id: str,
    hierarchy: HierarchySection,
    relationships: Mapping[str, Relationship],
) -> bool | None:
    """Return the orientation of a selected relationship."""
    if relationship_id in hierarchy.exclude:
        return None
    relationship = relationships.get(relationship_id)
    if relationship is not None and relationship.is_ancestry_defining:
        return True
    if relationship_id not in hierarchy.extra:
        return None
    reverse = relationships.get(relationship.reverse_relationship_id) if relationship else None
    if reverse is not None and reverse.is_ancestry_defining:
        return False
    raise HierarchyBuildError(
        "ANCESTRY_RELATIONSHIP_INVALID",
        f"Hierarchy extra {relationship_id!r} requires an ancestry-defining reverse relationship.",
    )


def hierarchy_directions(
    hierarchy: HierarchySection, relationships: Mapping[str, Relationship],
) -> tuple[dict[str, bool], tuple[Finding, ...]]:
    """Resolve hierarchy directions and report each invalid declaration."""
    directions = {}
    findings = []
    for rid in sorted(relationships.keys() | set(hierarchy.extra)):
        try:
            direction = parent_first(rid, hierarchy, relationships)
        except HierarchyBuildError as exc:
            findings.append(Finding(exc.code, Severity.ERROR, "descriptor", rid, str(exc)))
        else:
            if direction is not None:
                directions[rid] = direction
    return directions, tuple(findings)


def _active_edges(bundle: DeltaBundle, directions: Mapping[str, bool]) -> Iterator[Edge]:
    for row in bundle.concept_relationship:
        direction = directions.get(row.relationship_id)
        if row.is_valid and direction is not None:
            first, second = row.concept_id_1, row.concept_id_2
            parent, child = (first, second) if direction else (second, first)
            yield Edge(parent, child)


def _from_row(row: Concept_Ancestor) -> Edge:
    return Edge(
        row.ancestor_concept_id, row.descendant_concept_id,
        row.min_levels_of_separation, row.max_levels_of_separation,
    )


@dataclass(frozen=True)
class Ancestry:
    rows: tuple[Concept_Ancestor, ...]
    findings: tuple[Finding, ...] = ()
    retirements: tuple[tuple[int, int], ...] = ()
    remaps: tuple[tuple[int, int, int], ...] = ()

    @property
    def sha256(self) -> str:
        digest = hashlib.sha256()
        for row in self.rows:
            edge = _from_row(row)
            digest.update(f"{edge.parent},{edge.child},{edge.short},{edge.long}\n".encode("ascii"))
        return digest.hexdigest()


@dataclass(frozen=True)
class _Layer:
    bundle: DeltaBundle
    descriptor: Descriptor
    ownership: Ownership


def _referenced_concepts(
    bundles: Sequence[tuple[DeltaBundle, Descriptor]],
) -> set[int]:
    ids: set[int] = set()
    for bundle, _ in bundles:
        ids.update(row.concept_id for row in bundle.concept)
        for row in bundle.concept_relationship:
            ids.update((row.concept_id_1, row.concept_id_2))
        for row in bundle.concept_ancestor or ():
            ids.update((row.ancestor_concept_id, row.descendant_concept_id))
    return ids


def _selected_edges(
    layer: _Layer, relationships: Mapping[str, Relationship],
    concepts: Mapping[int, Concept], findings: list[Finding]
) -> tuple[set[Edge], set[Edge]]:
    """Return the layer's hierarchy edges, and those declared only by shipped ancestor rows.

    A shipped override row is a declaration, not a weighted path: a row at one level is a
    direct parent link and becomes a unit edge; deeper rows are only compared with the
    derived closure, so shipped levels never widen it.
    """
    hierarchy = layer.descriptor.hierarchy
    for rid in sorted(set(hierarchy.exclude) - relationships.keys()):
        findings.append(Finding(
            "ANCESTRY_EXCLUDE_UNKNOWN", Severity.ERROR, "descriptor", rid,
            "Excluded relationship is unknown.",
        ))
    directions, diagnostics = hierarchy_directions(hierarchy, relationships)
    findings.extend(diagnostics)
    for relationship in layer.bundle.relationship:
        rid = relationship.relationship_id
        if relationship.is_ancestry_defining and rid in hierarchy.extra:
            findings.append(Finding(
                "ANCESTRY_RELATIONSHIP_INVALID", Severity.ERROR, "descriptor", rid,
                "The release already defines ancestry for this relationship.",
            ))
    edges = set(_active_edges(layer.bundle, directions))
    shipped: set[Edge] = set()
    for row in layer.bundle.concept_ancestor or ():
        edge = _from_row(row)
        if edge.parent == edge.child and edge.short == edge.long == 0:
            continue
        if edge.short < 1 or edge.long < edge.short or edge.parent == edge.child:
            findings.append(Finding(
                "ANCESTRY_LEVELS_INVALID", Severity.ERROR, "concept_ancestor",
                f"{edge.parent}>{edge.child}", "Shipped ancestor levels are invalid.",
            ))
            continue
        if edge.short != 1:
            continue
        if edge.parent in layer.ownership.eligible and edge.child not in layer.ownership.new:
            target = concepts.get(edge.child)
            if layer.descriptor.overrides.permits("ancestry", (target.vocabulary_id if target else None,)):
                shipped.add(Edge(edge.parent, edge.child))
    return edges | shipped, shipped - edges


def _maps_to_targets(
    edges: Collection[Edge],
    bundles: Sequence[tuple[DeltaBundle, Descriptor]],
    concepts: dict[int, Concept],
    host: HostVocabulary,
) -> dict[int, set[int]]:
    parents = {
        edge.parent for edge in edges
        if edge.parent in concepts and not is_hierarchy_concept(concepts[edge.parent])
    }
    targets: dict[int, set[int]] = defaultdict(set)
    for row in host.maps_to(parents):
        targets[row.concept_id_1].add(row.concept_id_2)
    for bundle, _ in bundles:
        for row in bundle.concept_relationship:
            if row.relationship_id == "Maps to" and row.is_valid and row.concept_id_1 in parents:
                targets[row.concept_id_1].add(row.concept_id_2)
    missing = {cid for ids in targets.values() for cid in ids} - concepts.keys()
    concepts.update(host.concepts(missing))
    return targets


#: Why a hierarchy edge is not used. The finding's ``reason`` carries one of these.
DropReason = Literal[
    "CHILD_MISSING", "CHILD_INVALID", "CHILD_NOT_STANDARD",
    "PARENT_MISSING", "PARENT_INVALID", "PARENT_NOT_STANDARD",
    "PARENT_MAPS_TO_UNRESOLVED", "PARENT_MAPS_TO_CHILD", "SUPERSEDED_ENDPOINT",
]


_INELIGIBLE: dict[str, tuple[DropReason, DropReason, DropReason]] = {
    "Child": ("CHILD_MISSING", "CHILD_INVALID", "CHILD_NOT_STANDARD"),
    "Parent": ("PARENT_MISSING", "PARENT_INVALID", "PARENT_NOT_STANDARD"),
}


def _ineligible(cid: int, role: Literal["Child", "Parent"], concepts: Mapping[int, Concept]) -> tuple[DropReason, str]:
    missing, invalid, not_standard = _INELIGIBLE[role]
    concept = concepts.get(cid)
    if concept is None:
        return missing, f"{role} {cid} is not in the release, the host or a selected layer."
    if not concept.is_valid:
        return invalid, f"{role} {cid} is not valid (invalid_reason {concept.invalid_reason!r})."
    return not_standard, f"{role} {cid} is neither standard nor classification."


def _unique_target(
    parent: int, targets: Mapping[int, set[int]], concepts: Mapping[int, Concept], eligible: Collection[int],
) -> int | None:
    matches = targets.get(parent, set())
    mapped = next(iter(matches)) if len(matches) == 1 else None
    if mapped is not None and mapped in eligible and concepts[mapped].is_standard:
        return mapped
    return None


def _normalise_edges(
    edges: Iterable[Edge],
    concepts: Mapping[int, Concept],
    eligible: Collection[int],
    targets: Mapping[int, set[int]],
    remap: bool,
    findings: list[Finding],
    remaps: set[tuple[int, int, int]],
    remappable: Collection[tuple[int, int]],
    shipped: Collection[Edge],
) -> Iterator[Edge]:
    for edge in sorted(edges):
        parent, child = edge.parent, edge.child
        table = "concept_ancestor" if edge in shipped else "concept_relationship"
        key = f"{parent}>{child}"
        reason: DropReason | None = None
        severity = Severity.WARNING
        if child not in eligible:
            reason, message = _ineligible(child, "Child", concepts)
            if reason == "CHILD_NOT_STANDARD":
                # OMOP ancestry never includes non-standard concepts; this is expected, not a defect.
                severity = Severity.INFO
        elif parent not in eligible:
            mapped = _unique_target(parent, targets, concepts, eligible)
            if remap and (parent, child) in remappable and parent in concepts:
                if mapped == child:
                    reason, message = "PARENT_MAPS_TO_CHILD", f"Parent {parent} maps to the child {child} itself."
                elif mapped is not None:
                    findings.append(Finding(
                        "ANCESTRY_EDGE_REMAPPED", Severity.INFO, table, key,
                        f"Child {child} uses standard parent {mapped} in place of {parent}.",
                    ))
                    remaps.add((child, parent, mapped))
                    yield Edge(mapped, child, edge.short, edge.long)
                    continue
                else:
                    reason = "PARENT_MAPS_TO_UNRESOLVED"
                    message = f"Parent {parent} has no unique valid standard Maps to target."
            else:
                reason, message = _ineligible(parent, "Parent", concepts)
                if mapped is not None and mapped != child:
                    message += f" Its Maps to target {mapped} is standard: use it as the parent, or declare via_maps_to."
        if reason is not None:
            findings.append(Finding("ANCESTRY_EDGE_DROPPED", severity, table, key, message, reason=reason))
        else:
            yield edge


def _host_paths(
    edges: set[Edge], host: HostVocabulary, host_ids: Collection[int], retired: Collection[int],
    shipped_descendants: set[int] | None,
) -> tuple[Paths, Paths, set[Edge]]:
    # Only host endpoints belong to the topological graph. The host's existing
    # closure supplies exact weights for paths whose interior is wholly host-owned.
    starts = {edge.parent for edge in edges if edge.parent in host_ids}
    ends = {edge.child for edge in edges if edge.child in host_ids}
    prefixes: Paths = {cid: {cid: (0, 0)} for cid in starts | ends}
    suffixes: Paths = {cid: {cid: (0, 0)} for cid in ends}
    bridges: set[Edge] = set()
    for row in host.concept_ancestors_of(starts | ends):
        edge = _from_row(row)
        if edge.parent == edge.child or edge.parent in retired:
            continue
        add_path(prefixes[edge.child], edge.parent, edge.short, edge.long)
        if edge.parent in ends:
            bridges.add(edge)
    suffix_rows = (
        host.concept_descendants_of(ends)
        if shipped_descendants is None
        else host.concept_ancestors_of(shipped_descendants) if ends else ()
    )
    for row in suffix_rows:
        edge = _from_row(row)
        if edge.child not in retired and edge.parent in ends:
            add_path(suffixes[edge.parent], edge.child, edge.short, edge.long)
    return prefixes, suffixes, bridges


def _expand_paths(
    paths: Paths,
    layer_ids: Collection[int],
    prefixes: Paths,
    suffixes: Paths,
) -> Paths:
    result: Paths = {cid: {cid: (0, 0)} for cid in layer_ids}
    for child, ancestors in paths.items():
        for parent, (short, long) in ancestors.items():
            if parent == child:
                continue
            for descendant, (suffix_min, suffix_max) in suffixes.get(child, {child: (0, 0)}).items():
                dest = result.setdefault(descendant, {})
                for ancestor, (prefix_min, prefix_max) in prefixes.get(parent, {parent: (0, 0)}).items():
                    add_path(dest, ancestor, prefix_min + short + suffix_min, prefix_max + long + suffix_max)
    return result


def _compare_shipped(layer: _Layer, paths: Paths, findings: list[Finding]) -> None:
    for row in layer.bundle.concept_ancestor or ():
        edge = _from_row(row)
        levels = paths.get(edge.child, {}).get(edge.parent)
        if levels is None and edge.parent != edge.child:
            findings.append(Finding(
                "ANCESTRY_SHIPPED_MISMATCH", Severity.WARNING, "concept_ancestor",
                f"{edge.parent}>{edge.child}",
                f"No hierarchy path supports the shipped row {(edge.short, edge.long)}; it is not used.",
                reason="UNSUPPORTED",
            ))
        elif levels != (edge.short, edge.long):
            findings.append(Finding(
                "ANCESTRY_SHIPPED_MISMATCH", Severity.WARNING, "concept_ancestor",
                f"{edge.parent}>{edge.child}",
                f"Shipped levels {(edge.short, edge.long)} differ from computed levels {levels}.",
                reason="LEVELS",
            ))


def orphan_findings(
    bundle: DeltaBundle, descriptor: Descriptor, paths: Paths,
    layer_ids: Collection[int], connected: Collection[int],
) -> Iterator[Finding]:
    """Find standard layer concepts that violate the declared hierarchy expectation."""
    modes = descriptor.hierarchy.modes
    if "tree" not in modes and "grafted" not in modes:
        return
    for row in bundle.concept:
        cid = row.concept_id
        if not row.is_standard or cid not in paths:
            continue
        if "grafted" in modes:
            if not any(parent not in layer_ids for parent in paths[cid]):
                message = "Standard layer concept does not reach a host ancestor."
            else:
                continue
        elif cid not in connected:
            message = "Standard layer concept has neither a parent nor a child."
        else:
            continue
        yield Finding("ORPHAN_STANDARD_CONCEPT", Severity.WARNING, "concept", str(cid), message)


def build_profile_ancestry(
    bundles: Sequence[tuple[DeltaBundle, Descriptor]],
    host: HostVocabulary,
    *,
    host_concepts: dict[int, Concept] | None = None,
    ownership: Ownership | None = None,
    foreign_concepts: frozenset[int] = frozenset(),
    derive_rows: bool = True,
) -> Ancestry:
    """Check the joint DAG and derive rows that involve selected layer paths."""
    if host_concepts is None:
        host_concepts = host.concepts(_referenced_concepts(bundles))
    concepts = host_concepts.copy()
    relationships = host.relationships()
    layers = []
    for bundle, descriptor in bundles:
        local = {row.concept_id: row for row in bundle.concept}
        index = ownership or Ownership.index(bundle, descriptor, local, host_concepts.keys() | foreign_concepts)
        concepts.update({cid: local[cid] for cid in index.new})
        relationships.update({row.relationship_id: row for row in bundle.relationship})
        layers.append(_Layer(bundle, descriptor, index))

    findings: list[Finding] = []
    retired: dict[int, int] = {}
    for layer in layers:
        replacements, diagnostics = check_supersession(layer.bundle, layer.descriptor, host_concepts, layer.ownership)
        findings.extend(diagnostics)
        for cid, replacement in replacements.items():
            previous = retired.setdefault(cid, replacement)
            if previous != replacement:
                findings.append(Finding(
                    "SUPERSESSION_CROSSWALK_AMBIGUOUS", Severity.ERROR, "concept", str(cid),
                    f"Selected layers propose competing replacements {previous} and {replacement}.",
                ))
    selected = [_selected_edges(layer, relationships, concepts, findings) for layer in layers]
    # Maps to targets of ineligible parents: re-pointed under via_maps_to, suggested otherwise.
    targets = _maps_to_targets(set().union(*(edges for edges, _ in selected)), bundles, concepts, host)
    local_ids = frozenset().union(*(layer.ownership.new for layer in layers))
    host_ids = {
        cid for cid, concept in concepts.items()
        if cid not in local_ids and is_hierarchy_concept(concept)
    }
    layer_ids = frozenset().union(*(layer.ownership.eligible for layer in layers))
    eligible = host_ids | layer_ids

    active: set[Edge] = set()
    remaps: set[tuple[int, int, int]] = set()
    for layer, (edges, shipped) in zip(layers, selected, strict=True):
        remappable = {
            (row.concept_id_2, row.concept_id_1)
            for row in layer.bundle.concept_relationship if row.is_valid and row.relationship_id == "Is a"
        } | {
            (row.concept_id_1, row.concept_id_2)
            for row in layer.bundle.concept_relationship if row.is_valid and row.relationship_id == "Subsumes"
        }
        active.update(_normalise_edges(
            edges, concepts, eligible, targets, "via_maps_to" in layer.descriptor.hierarchy.modes,
            findings, remaps, remappable, shipped,
        ))
    if retired:
        replaced = set()
        for edge in active:
            moved = Edge(retired.get(edge.parent, edge.parent), retired.get(edge.child, edge.child), edge.short, edge.long)
            if moved.parent == moved.child:
                # The edge linked a replacement to the host concept it retires.
                findings.append(Finding(
                    "ANCESTRY_EDGE_DROPPED", Severity.INFO, "concept_relationship", f"{edge.parent}>{edge.child}",
                    f"Edge links replacement {moved.parent} to the host concept it supersedes.",
                    reason="SUPERSEDED_ENDPOINT",
                ))
            else:
                replaced.add(moved)
        active = replaced
        for row in (*host.concept_ancestors_of(retired), *host.concept_descendants_of(retired)):
            edge = _from_row(row)
            if edge.parent != edge.child:
                active.add(Edge(
                    retired.get(edge.parent, edge.parent), retired.get(edge.child, edge.child),
                    edge.short, edge.long,
                ))
        host_ids.difference_update(retired)
    shipped_descendants = None if derive_rows else {
        row.descendant_concept_id for layer in layers for row in layer.bundle.concept_ancestor or ()
        if row.descendant_concept_id not in layer_ids
    }
    prefixes, suffixes, bridges = _host_paths(active, host, host_ids, retired, shipped_descendants)
    try:
        through = marked_path_levels(active, bridges, cycle="ANCESTRY_CYCLE")
    except HierarchyBuildError as exc:
        findings.append(Finding(
            exc.code, Severity.ERROR, "concept_ancestor", "cycle", f"Hierarchy cycle {exc}.",
        ))
        return Ancestry((), tuple(findings))
    expanded = _expand_paths(through, layer_ids, prefixes, suffixes)
    connected = {cid for edge in active for cid in (edge.parent, edge.child)}
    for layer in layers:
        _compare_shipped(layer, expanded, findings)
        findings.extend(orphan_findings(layer.bundle, layer.descriptor, expanded, layer_ids, connected | structure_endpoints(layer.bundle, layer.descriptor)))
    rows = ()
    if derive_rows:
        rows = tuple(
            Concept_Ancestor(
                ancestor_concept_id=parent, descendant_concept_id=child,
                min_levels_of_separation=levels[0], max_levels_of_separation=levels[1],
            )
            for parent, child, levels in sorted(
                (parent, child, levels)
                for child, ancestors in expanded.items()
                for parent, levels in ancestors.items()
            )
        )
    return Ancestry(rows, tuple(findings), tuple(sorted(retired.items())), tuple(sorted(remaps)))


def build_ancestry(
    bundle: DeltaBundle, descriptor: Descriptor, host: HostVocabulary, *,
    foreign_concepts: frozenset[int] = frozenset(),
) -> Ancestry:
    """Derive one layer against the host without publishing a profile."""
    return build_profile_ancestry(((bundle, descriptor),), host, foreign_concepts=foreign_concepts)
