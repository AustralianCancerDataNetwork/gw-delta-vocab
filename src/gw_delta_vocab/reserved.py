"""Reserved concept_id blocks and the installed layers a new layer is checked against."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files

from omop_alchemy.cdm.model.vocabulary import Concept


@dataclass(frozen=True)
class ReservedBlock:
    name: str
    start: int
    end: int
    status: str = "active"

    def intersects(self, low: int, high: int) -> bool:
        return low <= self.end and self.start <= high


@dataclass(frozen=True)
class KnownLayer:
    """What validation needs to know about a layer that is already installed."""

    layer_id: str
    version: str
    id_range: tuple[int, int]
    vocabulary_ids: frozenset[str] = frozenset()
    concept_class_ids: frozenset[str] = frozenset()
    relationship_ids: frozenset[str] = frozenset()
    domain_ids: frozenset[str] = frozenset()
    concept_ids: frozenset[int] = field(default=frozenset())
    takes_over_block: str | None = None
    concepts_by_id: Mapping[int, Concept] = field(default_factory=dict, repr=False, compare=False)

    @property
    def key(self) -> str:
        return f"{self.layer_id}@{self.version}"

    def overlaps(self, low: int, high: int) -> bool:
        return low <= self.id_range[1] and self.id_range[0] <= high


def load_reserved_blocks() -> tuple[ReservedBlock, ...]:
    resource = files("gw_delta_vocab").joinpath("resources", "reserved_ranges.toml")
    data = tomllib.loads(resource.read_text(encoding="utf-8"))
    return tuple(
        ReservedBlock(
            name=str(entry["name"]),
            start=int(entry["start"]),
            end=int(entry["end"]),
            status=str(entry.get("status", "active")),
        )
        for entry in data.get("block", [])
    )
