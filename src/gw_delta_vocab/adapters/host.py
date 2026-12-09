"""Read-only view of the host vocabulary, used only out of process (setup steps, CLI).

The plugin is restricted, so ``build()`` has no host session: nothing in-process
may depend on this module. The live view reads through the host's **vocab** role.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Class,
    Concept_Relationship,
    Domain,
    Relationship,
    Vocabulary,
)
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, aliased

if TYPE_CHECKING:
    from groundworkers.config import AppConfig

BATCH = 1000
SNAPSHOT_FORMAT = "gw-delta-vocab/host-snapshot/1"


@dataclass(frozen=True)
class HostConcept:
    concept_id: int
    concept_name: str
    domain_id: str
    vocabulary_id: str
    concept_class_id: str
    standard_concept: str | None
    invalid_reason: str | None


@dataclass(frozen=True)
class HostRelationship:
    relationship_id: str
    reverse_relationship_id: str
    is_hierarchical: bool
    defines_ancestry: bool


@dataclass(frozen=True)
class AncestorRow:
    ancestor_concept_id: int
    descendant_concept_id: int
    min_levels_of_separation: int
    max_levels_of_separation: int


@dataclass(frozen=True)
class UsageTriple:
    """One distinct (source class, target class, target standard flag) of a relationship."""

    source_class_id: str
    target_class_id: str
    target_standard: str | None


class HostVocabView(Protocol):
    def vocabulary_version(self) -> str: ...

    def concepts(self, ids: Iterable[int]) -> dict[int, HostConcept]: ...

    def vocabulary_ids(self) -> set[str]: ...

    def concept_class_ids(self) -> set[str]: ...

    def domain_ids(self) -> set[str]: ...

    def relationships(self) -> dict[str, HostRelationship]: ...

    def relationship_usage(self, relationship_id: str) -> frozenset[UsageTriple]:
        """Distinct class triples over the host's active rows of one relationship."""
        ...

    def standard_concepts_named(self, names: Iterable[str]) -> dict[str, tuple[HostConcept, ...]]:
        """Valid ``S`` concepts whose name matches case-insensitively, keyed by lowercased name."""
        ...

    def concept_ancestors_of(self, ids: Iterable[int]) -> list[AncestorRow]: ...


def _batches(values: Iterable[Any]) -> Iterator[list[Any]]:
    ordered = sorted(set(values))
    for start in range(0, len(ordered), BATCH):
        yield ordered[start : start + BATCH]


def _host_concept(row: Any) -> HostConcept:
    return HostConcept(
        concept_id=int(row.concept_id),
        concept_name=row.concept_name,
        domain_id=row.domain_id,
        vocabulary_id=row.vocabulary_id,
        concept_class_id=row.concept_class_id,
        standard_concept=row.standard_concept or None,
        invalid_reason=row.invalid_reason or None,
    )


_CONCEPT_COLUMNS = (
    Concept.concept_id,
    Concept.concept_name,
    Concept.domain_id,
    Concept.vocabulary_id,
    Concept.concept_class_id,
    Concept.standard_concept,
    Concept.invalid_reason,
)


class SqlHostVocabView:
    """Live view over the host's routed vocabulary tables (read-only engines)."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory
        self._usage: dict[str, frozenset[UsageTriple]] = {}
        self._relationships: dict[str, HostRelationship] | None = None

    def _all(self, statement: Select[Any]) -> list[Any]:
        with self._session_factory() as session:
            return list(session.execute(statement).all())

    def vocabulary_version(self) -> str:
        rows = self._all(
            select(Vocabulary.vocabulary_version).where(Vocabulary.vocabulary_id == "None")
        )
        return str(rows[0][0]) if rows and rows[0][0] else "unknown"

    def concepts(self, ids: Iterable[int]) -> dict[int, HostConcept]:
        found: dict[int, HostConcept] = {}
        for batch in _batches(ids):
            for row in self._all(select(*_CONCEPT_COLUMNS).where(Concept.concept_id.in_(batch))):
                concept = _host_concept(row)
                found[concept.concept_id] = concept
        return found

    def vocabulary_ids(self) -> set[str]:
        return {row[0] for row in self._all(select(Vocabulary.vocabulary_id))}

    def concept_class_ids(self) -> set[str]:
        return {row[0] for row in self._all(select(Concept_Class.concept_class_id))}

    def domain_ids(self) -> set[str]:
        return {row[0] for row in self._all(select(Domain.domain_id))}

    def relationships(self) -> dict[str, HostRelationship]:
        if self._relationships is None:
            rows = self._all(
                select(
                    Relationship.relationship_id,
                    Relationship.reverse_relationship_id,
                    Relationship.is_hierarchical,
                    Relationship.defines_ancestry,
                )
            )
            self._relationships = {
                row.relationship_id: HostRelationship(
                    relationship_id=row.relationship_id,
                    reverse_relationship_id=row.reverse_relationship_id,
                    is_hierarchical=str(row.is_hierarchical) == "1",
                    defines_ancestry=str(row.defines_ancestry) == "1",
                )
                for row in rows
            }
        return dict(self._relationships)

    def relationship_usage(self, relationship_id: str) -> frozenset[UsageTriple]:
        cached = self._usage.get(relationship_id)
        if cached is not None:
            return cached
        source = aliased(Concept)
        target = aliased(Concept)
        statement = (
            select(source.concept_class_id, target.concept_class_id, target.standard_concept)
            .distinct()
            .select_from(Concept_Relationship)
            .join(source, source.concept_id == Concept_Relationship.concept_id_1)
            .join(target, target.concept_id == Concept_Relationship.concept_id_2)
            .where(
                Concept_Relationship.relationship_id == relationship_id,
                Concept_Relationship.invalid_reason.is_(None),
            )
        )
        usage = frozenset(
            UsageTriple(row[0], row[1], row[2] or None) for row in self._all(statement)
        )
        self._usage[relationship_id] = usage
        return usage

    def standard_concepts_named(self, names: Iterable[str]) -> dict[str, tuple[HostConcept, ...]]:
        matches: dict[str, list[HostConcept]] = {}
        lowered = func.lower(Concept.concept_name)
        for batch in _batches(name.lower() for name in names):
            statement = select(*_CONCEPT_COLUMNS).where(
                lowered.in_(batch),
                Concept.standard_concept == "S",
                Concept.invalid_reason.is_(None),
            )
            for row in self._all(statement):
                concept = _host_concept(row)
                matches.setdefault(concept.concept_name.lower(), []).append(concept)
        return {
            name: tuple(sorted(found, key=lambda c: c.concept_id)) for name, found in matches.items()
        }

    def concept_ancestors_of(self, ids: Iterable[int]) -> list[AncestorRow]:
        rows: list[AncestorRow] = []
        for batch in _batches(ids):
            statement = (
                select(
                    Concept_Ancestor.ancestor_concept_id,
                    Concept_Ancestor.descendant_concept_id,
                    Concept_Ancestor.min_levels_of_separation,
                    Concept_Ancestor.max_levels_of_separation,
                )
                .join(Concept, Concept.concept_id == Concept_Ancestor.ancestor_concept_id)
                .where(
                    Concept_Ancestor.descendant_concept_id.in_(batch),
                    Concept.standard_concept.in_(("S", "C")),
                    Concept.invalid_reason.is_(None),
                )
            )
            rows.extend(AncestorRow(*(int(value) for value in row)) for row in self._all(statement))
        return sorted(rows, key=lambda r: (r.ancestor_concept_id, r.descendant_concept_id))


@contextmanager
def open_host_config(config_path: str | Path | None) -> Iterator[AppConfig]:
    """Resolve the host's read-only engines and dispose them after the setup command."""
    from groundworkers.plugins import build_app_config

    config = build_app_config(config_path=config_path)
    try:
        yield config
    finally:
        config.cdm_engine.dispose()
        if config.cdm_vocab_engine is not config.cdm_engine:
            config.cdm_vocab_engine.dispose()


@contextmanager
def open_host_view(config_path: str | Path | None) -> Iterator[SqlHostVocabView]:
    """Open the stack's host vocabulary read-only."""
    with open_host_config(config_path) as config:
        yield SqlHostVocabView(config.cdm_session_factory)


class SnapshotHostVocabView:
    """A host view served from a snapshot file (steward CI, offline tests).

    A snapshot holds only what validating one release needed: concept ids that
    were looked up and absent stay absent, so a snapshot taken for one release
    can report false ``B-REF-MISSING`` findings for another.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        if data.get("format") != SNAPSHOT_FORMAT:
            raise ValueError(f"Not a host snapshot (expected format {SNAPSHOT_FORMAT!r}).")
        self._version = str(data["vocabulary_version"])
        self._vocabulary_ids = set(data["vocabulary_ids"])
        self._concept_class_ids = set(data["concept_class_ids"])
        self._domain_ids = set(data["domain_ids"])
        self._relationships = {
            key: HostRelationship(**value) for key, value in data["relationships"].items()
        }
        self._concepts = {int(key): HostConcept(**value) for key, value in data["concepts"].items()}
        self._usage = {
            key: frozenset(UsageTriple(*triple) for triple in value)
            for key, value in data["relationship_usage"].items()
        }
        self._names = {
            key: tuple(HostConcept(**value) for value in values)
            for key, values in data["standard_names"].items()
        }
        self._ancestors = [AncestorRow(*row) for row in data.get("ancestors", [])]

    @classmethod
    def from_file(cls, path: Path) -> SnapshotHostVocabView:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def vocabulary_version(self) -> str:
        return self._version

    def concepts(self, ids: Iterable[int]) -> dict[int, HostConcept]:
        return {i: self._concepts[i] for i in ids if i in self._concepts}

    def vocabulary_ids(self) -> set[str]:
        return set(self._vocabulary_ids)

    def concept_class_ids(self) -> set[str]:
        return set(self._concept_class_ids)

    def domain_ids(self) -> set[str]:
        return set(self._domain_ids)

    def relationships(self) -> dict[str, HostRelationship]:
        return dict(self._relationships)

    def relationship_usage(self, relationship_id: str) -> frozenset[UsageTriple]:
        return self._usage.get(relationship_id, frozenset())

    def standard_concepts_named(self, names: Iterable[str]) -> dict[str, tuple[HostConcept, ...]]:
        wanted = {name.lower() for name in names}
        return {name: found for name, found in self._names.items() if name in wanted}

    def concept_ancestors_of(self, ids: Iterable[int]) -> list[AncestorRow]:
        wanted = set(ids)
        return [row for row in self._ancestors if row.descendant_concept_id in wanted]


class RecordingHostView:
    """Wraps a live view and records every answer, to write a snapshot afterwards."""

    def __init__(self, inner: HostVocabView) -> None:
        self._inner = inner
        self._concepts: dict[int, HostConcept] = {}
        self._usage: dict[str, frozenset[UsageTriple]] = {}
        self._names: dict[str, tuple[HostConcept, ...]] = {}
        self._ancestors: set[AncestorRow] = set()

    def vocabulary_version(self) -> str:
        return self._inner.vocabulary_version()

    def concepts(self, ids: Iterable[int]) -> dict[int, HostConcept]:
        found = self._inner.concepts(ids)
        self._concepts.update(found)
        return found

    def vocabulary_ids(self) -> set[str]:
        return self._inner.vocabulary_ids()

    def concept_class_ids(self) -> set[str]:
        return self._inner.concept_class_ids()

    def domain_ids(self) -> set[str]:
        return self._inner.domain_ids()

    def relationships(self) -> dict[str, HostRelationship]:
        return self._inner.relationships()

    def relationship_usage(self, relationship_id: str) -> frozenset[UsageTriple]:
        usage = self._inner.relationship_usage(relationship_id)
        self._usage[relationship_id] = usage
        return usage

    def standard_concepts_named(self, names: Iterable[str]) -> dict[str, tuple[HostConcept, ...]]:
        found = self._inner.standard_concepts_named(names)
        self._names.update(found)
        return found

    def concept_ancestors_of(self, ids: Iterable[int]) -> list[AncestorRow]:
        rows = self._inner.concept_ancestors_of(ids)
        self._ancestors.update(rows)
        return rows

    def snapshot(self) -> dict[str, Any]:
        """A deterministic snapshot of the whole-table facts plus everything recorded."""
        return {
            "format": SNAPSHOT_FORMAT,
            "vocabulary_version": self.vocabulary_version(),
            "vocabulary_ids": sorted(self.vocabulary_ids()),
            "concept_class_ids": sorted(self.concept_class_ids()),
            "domain_ids": sorted(self.domain_ids()),
            "relationships": {
                key: asdict(value) for key, value in sorted(self.relationships().items())
            },
            "concepts": {str(key): asdict(self._concepts[key]) for key in sorted(self._concepts)},
            "relationship_usage": {
                key: sorted(
                    ([t.source_class_id, t.target_class_id, t.target_standard] for t in value),
                    key=lambda t: (t[0], t[1], t[2] or ""),
                )
                for key, value in sorted(self._usage.items())
            },
            "standard_names": {
                key: [asdict(concept) for concept in value]
                for key, value in sorted(self._names.items())
            },
            "ancestors": sorted(
                [list(asdict(row).values()) for row in self._ancestors],
            ),
        }
