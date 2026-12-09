"""Transitive structure paths for explicitly declared whole-to-part relationships."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from gw_delta_vocab.adapters.host import HostVocabView
from gw_delta_vocab.descriptor import ClosureDirection, Descriptor
from gw_delta_vocab.model import DeltaBundle

type Levels = tuple[int, int]
type Paths = dict[int, dict[int, Levels]]  # descendant -> ancestor -> levels


class HierarchyBuildError(ValueError):
    """A release cannot be represented as an additive hierarchy or structure DAG."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def add_path(paths: dict[int, Levels], ancestor: int, short: int, long: int) -> None:
    previous = paths.get(ancestor)
    paths[ancestor] = (
        (short, long)
        if previous is None
        else (min(short, previous[0]), max(long, previous[1]))
    )


def path_levels(edges: Iterable[tuple[int, int, int, int]], *, cycle: str) -> Paths:
    """Propagate shortest and longest distances once, in parent-before-child order."""
    parents: Paths = {}
    order: TopologicalSorter[int] = TopologicalSorter()
    for parent, child, short, long in edges:
        order.add(child, parent)
        add_path(parents.setdefault(child, {}), parent, short, long)

    ancestors: Paths = {}
    try:
        for child in order.static_order():
            paths: dict[int, Levels] = {child: (0, 0)}
            for parent, (short, long) in parents.get(child, {}).items():
                for ancestor, (prefix_short, prefix_long) in ancestors[parent].items():
                    add_path(paths, ancestor, prefix_short + short, prefix_long + long)
            ancestors[child] = paths
    except CycleError as exc:
        chain = " -> ".join(map(str, exc.args[1]))
        raise HierarchyBuildError(cycle, chain) from exc
    return ancestors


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
) -> Iterator[tuple[int, int, int, int]]:
    for row in bundle.concept_relationship:
        if row.relationship_id != relationship_id or not row.is_valid:
            continue
        if direction == "up":
            yield row.concept_id_2, row.concept_id_1, 1, 1
        else:
            yield row.concept_id_1, row.concept_id_2, 1, 1


def _structure_relationships(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    host: HostVocabView,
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
                "M3-CLOSURE-RELATIONSHIP",
                f"Cannot enable structure closure on both {rid!r} and {reverse!r}.",
            )
    for rid, reverse in reverses.items():
        if reverse is None or reverse not in relationships:
            raise HierarchyBuildError(
                "M3-CLOSURE-RELATIONSHIP",
                f"{rid!r} needs a known reverse relationship for structure closure.",
            )
    return tuple(selected)


def build_structure_closure(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    host: HostVocabView,
) -> tuple[StructureRow, ...]:
    rows: list[StructureRow] = []
    for relationship_id in _structure_relationships(bundle, descriptor, host):
        direction = descriptor.relationship_semantics[relationship_id].direction
        assert direction is not None, "Closure direction is required by the descriptor."
        try:
            paths = path_levels(
                _structure_edges(bundle, relationship_id, direction),
                cycle="M3-CLOSURE-CYCLE",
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
