"""Read the host vocabulary through the routed, read-only CDM session."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING

from omop_alchemy.cdm.model.flags import normalised_flag
from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Class,
    Concept_Relationship,
    Domain,
    Relationship,
    Vocabulary,
)
from omop_alchemy.cdm.query import ConceptFilter
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, aliased

if TYPE_CHECKING:
    from groundworkers.config import AppConfig

BATCH = 1000


@dataclass(frozen=True)
class UsageTriple:
    """Distinct class and standardness information for one relationship use."""

    source_class_id: str
    target_class_id: str
    target_standard: str | None


class HostVocabulary:
    """Vocabulary reads shared by validation and profile composition."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory
        self._usage: dict[str, frozenset[UsageTriple]] = {}
        self._relationships: dict[str, Relationship] | None = None

    def _scalars[T](self, statement: Select[tuple[T]]) -> list[T]:
        with self._session_factory() as session:
            return list(session.scalars(statement))

    def vocabulary_version(self) -> str:
        versions = self._scalars(
            select(Vocabulary.vocabulary_version).where(Vocabulary.vocabulary_id == "None")
        )
        return str(versions[0]) if versions and versions[0] else "unknown"

    def concepts(self, ids: Iterable[int]) -> dict[int, Concept]:
        return {
            row.concept_id: row
            for batch in batched(sorted(set(ids)), BATCH)
            for row in self._scalars(ConceptFilter(concept_ids=batch).apply(select(Concept)))
        }

    def vocabulary_ids(self) -> set[str]:
        return set(self._scalars(select(Vocabulary.vocabulary_id)))

    def concept_class_ids(self) -> set[str]:
        return set(self._scalars(select(Concept_Class.concept_class_id)))

    def domain_ids(self) -> set[str]:
        return set(self._scalars(select(Domain.domain_id)))

    def relationships(self) -> dict[str, Relationship]:
        if self._relationships is None:
            self._relationships = {
                row.relationship_id: row for row in self._scalars(select(Relationship))
            }
        return self._relationships.copy()

    def relationship_usage(self, relationship_id: str) -> frozenset[UsageTriple]:
        if relationship_id not in self._usage:
            source, target = aliased(Concept), aliased(Concept)
            statement = (
                select(source.concept_class_id, target.concept_class_id, target.standard_concept)
                .distinct()
                .select_from(Concept_Relationship)
                .join(source, source.concept_id == Concept_Relationship.concept_id_1)
                .join(target, target.concept_id == Concept_Relationship.concept_id_2)
                .where(
                    Concept_Relationship.relationship_id == relationship_id,
                    Concept_Relationship.is_valid_expr(),
                    source.is_valid_expr(),
                    target.is_valid_expr(),
                )
            )
            with self._session_factory() as session:
                self._usage[relationship_id] = frozenset(
                    UsageTriple(source_class, target_class, normalised_flag(standard))
                    for source_class, target_class, standard in session.execute(statement)
                )
        return self._usage[relationship_id]

    def standard_concepts_named(self, names: Iterable[str]) -> dict[str, tuple[Concept, ...]]:
        found: dict[str, list[Concept]] = {}
        lowered = func.lower(Concept.concept_name)
        for batch in batched(sorted({name.lower() for name in names}), BATCH):
            query = select(Concept).where(lowered.in_(batch)).order_by(Concept.concept_id)
            for row in self._scalars(ConceptFilter(require_standard=True, require_active=True).apply(query)):
                found.setdefault(row.concept_name.lower(), []).append(row)
        return {name: tuple(rows) for name, rows in found.items()}

    def _ancestor_rows(
        self, ids: Iterable[int], *, descendants: bool
    ) -> Iterator[Concept_Ancestor]:
        parent = Concept_Ancestor.ancestor_concept_id
        child = Concept_Ancestor.descendant_concept_id
        anchor, endpoint = (parent, child) if descendants else (child, parent)
        query = ConceptFilter(
            require_standard=True, include_classification=True, require_active=True
        ).apply(select(Concept_Ancestor).join(Concept, Concept.concept_id == endpoint))
        for batch in batched(sorted(set(ids)), BATCH):
            yield from self._scalars(query.where(anchor.in_(batch), parent != child))

    def concept_ancestors_of(self, ids: Iterable[int]) -> Iterator[Concept_Ancestor]:
        """Read valid non-self host ancestors of the given descendants."""
        return self._ancestor_rows(ids, descendants=False)

    def concept_descendants_of(self, ids: Iterable[int]) -> Iterator[Concept_Ancestor]:
        """Read valid non-self host descendants of the given ancestors."""
        return self._ancestor_rows(ids, descendants=True)

    def maps_to(self, ids: Iterable[int]) -> Iterator[Concept_Relationship]:
        """Read active host Maps to relationships for selected source concepts."""
        for batch in batched(sorted(set(ids)), BATCH):
            yield from self._scalars(
                select(Concept_Relationship).where(
                    Concept_Relationship.concept_id_1.in_(batch),
                    Concept_Relationship.relationship_id == "Maps to",
                    Concept_Relationship.is_valid_expr(),
                )
            )


@contextmanager
def open_host_config(config_path: str | Path | None) -> Generator[AppConfig]:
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
def open_host_view(config_path: str | Path | None) -> Generator[HostVocabulary]:
    """Open the stack's host vocabulary read-only."""
    with open_host_config(config_path) as config:
        yield HostVocabulary(config.cdm_session_factory)
