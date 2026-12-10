"""Transitive structure paths for explicitly declared whole-to-part relationships."""

from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import NamedTuple

from gw_delta_vocab.adapters.host import HostVocabulary
from gw_delta_vocab.descriptor import ClosureDirection, Descriptor
from gw_delta_vocab.findings import FindingCode
from gw_delta_vocab.model import DeltaBundle

type Levels = tuple[int, int]
type Paths = dict[int, dict[int, Levels]]  # descendant -> ancestor -> levels


class Edge(NamedTuple):
    parent: int
    child: int
    short: int = 1
    long: int = 1


class HierarchyBuildError(ValueError):
    """A release cannot be represented as an additive hierarchy or structure DAG."""

    def __init__(self, code: FindingCode, message: str) -> None:
        self.code = code
        super().__init__(message)


def add_path(paths: dict[int, Levels], ancestor: int, short: int, long: int) -> None:
    previous = paths.get(ancestor)
    paths[ancestor] = (
        (short, long)
        if previous is None
        else (min(short, previous[0]), max(long, previous[1]))
    )


def _hierarchy(edges: Iterable[Edge]) -> tuple[dict[int, list[Edge]], TopologicalSorter[int]]:
    parents: dict[int, list[Edge]] = {}
    order: TopologicalSorter[int] = TopologicalSorter()
    for edge in edges:
        order.add(edge.child, edge.parent)
        parents.setdefault(edge.child, []).append(edge)
    return parents, order


def _topological(order: TopologicalSorter[int], cycle: FindingCode) -> Iterator[int]:
    try:
        yield from order.static_order()
    except CycleError as exc:
        chain = " -> ".join(map(str, exc.args[1]))
        raise HierarchyBuildError(cycle, chain) from exc


def _extend(destination: dict[int, Levels], prefixes: dict[int, Levels], edge: Edge) -> None:
    for ancestor, (short, long) in prefixes.items():
        add_path(destination, ancestor, short + edge.short, long + edge.long)


def path_levels(edges: Iterable[Edge], *, cycle: FindingCode) -> Paths:
    """Propagate minimum and maximum levels in parent-before-child order."""
    parents, order = _hierarchy(edges)
    ancestors: Paths = {}
    for child in _topological(order, cycle):
        paths: dict[int, Levels] = {child: (0, 0)}
        for edge in parents.get(child, ()):
            _extend(paths, ancestors[edge.parent], edge)
        ancestors[child] = paths
    return ancestors


def marked_path_levels(edges: Collection[Edge], bridges: Collection[Edge], *, cycle: FindingCode) -> Paths:
    """Return paths that traverse at least one layer edge and reject combined cycles."""
    if not bridges:
        return path_levels(sorted(edges), cycle=cycle)
    from collections import Counter

    combined = sorted(set(edges) | set(bridges))
    parents, order = _hierarchy(combined)
    remaining = Counter(edge.parent for edge in combined)
    all_paths: Paths = {}
    marked: Paths = {}
    for child in _topological(order, cycle):
        prefixes: dict[int, Levels] = {child: (0, 0)}
        selected: dict[int, Levels] = {}
        for edge in parents.get(child, ()):
            parent = edge.parent
            _extend(prefixes, all_paths[parent], edge)
            _extend(selected, all_paths[parent] if edge in edges else marked[parent], edge)
            remaining[parent] -= 1
            if not remaining[parent]:
                del all_paths[parent]
        if remaining[child]:
            all_paths[child] = prefixes
        marked[child] = selected
    return marked


@dataclass(frozen=True, order=True)
class StructureRow:
    relationship_id: str
    whole_concept_id: int
    part_concept_id: int
    min_levels: int
    max_levels: int


def _structure_edges(
    bundle: DeltaBundle,
    relationship_id: str,
    direction: ClosureDirection,
) -> Iterator[Edge]:
    for row in bundle.concept_relationship:
        if row.relationship_id != relationship_id or not row.is_valid:
            continue
        if direction == "up":
            yield Edge(row.concept_id_2, row.concept_id_1)
        else:
            yield Edge(row.concept_id_1, row.concept_id_2)


def _structure_relationships(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    host: HostVocabulary,
) -> tuple[str, ...]:
    selected = sorted(
        rid
        for rid, semantics in descriptor.relationship_semantics.items()
        if semantics.closure
    )
    if not selected:
        return ()
    layer = {row.relationship_id: row for row in bundle.relationship}
    relationships = host.relationships() | layer
    reverses = {
        rid: relationships[rid].reverse_relationship_id
        if rid in relationships
        else None
        for rid in selected
    }
    for rid, reverse in reverses.items():
        if reverse in reverses:
            raise HierarchyBuildError(
                "STRUCTURE_RELATIONSHIP_INVALID",
                f"Cannot enable structure closure on both {rid!r} and {reverse!r}.",
            )
    for rid, reverse in reverses.items():
        if reverse is None or reverse not in relationships:
            raise HierarchyBuildError(
                "STRUCTURE_RELATIONSHIP_INVALID",
                f"{rid!r} needs a known reverse relationship for structure closure.",
            )
    return tuple(selected)


def build_structure_closure(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    host: HostVocabulary,
) -> tuple[StructureRow, ...]:
    rows: list[StructureRow] = []
    for relationship_id in _structure_relationships(bundle, descriptor, host):
        direction = descriptor.relationship_semantics[relationship_id].direction
        assert direction is not None, "Closure direction is required by the descriptor."
        try:
            paths = path_levels(
                _structure_edges(bundle, relationship_id, direction),
                cycle="STRUCTURE_CYCLE",
            )
        except HierarchyBuildError as exc:
            raise HierarchyBuildError(exc.code, f"{relationship_id}: {exc}") from exc
        rows.extend(
            StructureRow(relationship_id, whole, part, *levels)
            for part, wholes in paths.items()
            for whole, levels in wholes.items()
            if whole != part
        )
    return tuple(sorted(rows))


def structure_endpoints(bundle: DeltaBundle, descriptor: Descriptor) -> set[int]:
    """Return parent and child IDs connected by declared structure relationships."""
    selected = {rid for rid, spec in descriptor.relationship_semantics.items() if spec.closure}
    return {
        cid for row in bundle.concept_relationship if row.is_valid and row.relationship_id in selected
        for cid in (row.concept_id_1, row.concept_id_2)
    }
