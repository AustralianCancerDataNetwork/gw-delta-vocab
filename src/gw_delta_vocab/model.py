"""Typed, layout-independent model of one delta vocabulary release."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Class,
    Concept_Relationship,
    Concept_Synonym,
    Domain,
    Drug_Strength,
    Relationship,
    Source_To_Concept_Map,
    Vocabulary,
)

#: Lowest concept_id OMOP reserves for site and community extensions.
CUSTOM_CONCEPT_FLOOR = 2_000_000_000


class Severity(StrEnum):
    ERROR = "error"
    WARN = "warn"
    INFO = "info"


@dataclass(frozen=True, order=True)
class Finding:
    """One validation or intake result. Sorts by code, table, then key."""

    code: str
    severity: Severity
    table: str
    key: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "table": self.table,
            "key": self.key,
            "message": self.message,
        }


@dataclass(frozen=True)
class ProvenanceRow:
    """SSSOM-shaped provenance for one concept or concept_relationship row.

    ``subject_key`` is ``(concept_id, concept_code)`` for concepts and
    ``(concept_id_1, concept_id_2, relationship_id)`` for relationships.
    """

    subject_type: Literal["concept", "relationship"]
    subject_key: tuple[Any, ...]
    confidence: float | None
    predicate_id: str | None
    mapping_justification: str | None
    mapping_provider: str | None
    author_id: str | None
    author_label: str | None
    reviewer_id: str | None
    reviewer_label: str | None
    mapping_tool: str | None
    mapping_tool_version: str | None


@dataclass(frozen=True)
class SourceInfo:
    """Where a bundle came from and what intake found about the files."""

    path: Path
    layout: str
    manifest: dict[str, Any] | None
    file_sha256: dict[str, str]
    findings: tuple[Finding, ...] = ()
    #: What the release says it is (manifest ``vocabulary_id`` and ``release``).
    release_vocabulary_id: str | None = None
    release_version: str | None = None

    @property
    def bundle_sha256(self) -> str:
        """Hash of the sorted ``name:sha256`` lines of every file intake read."""
        lines = "".join(f"{name}:{digest}\n" for name, digest in sorted(self.file_sha256.items()))
        return hashlib.sha256(lines.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DeltaBundle:
    source: SourceInfo
    vocabulary: tuple[Vocabulary, ...]
    concept_class: tuple[Concept_Class, ...]
    concept: tuple[Concept, ...]
    relationship: tuple[Relationship, ...]
    concept_relationship: tuple[Concept_Relationship, ...]
    domain: tuple[Domain, ...] = ()
    concept_ancestor: tuple[Concept_Ancestor, ...] | None = None
    concept_synonym: tuple[Concept_Synonym, ...] | None = None
    provenance: tuple[ProvenanceRow, ...] = field(default=())
    drug_strength: tuple[Drug_Strength, ...] = ()
    source_to_concept_map: tuple[Source_To_Concept_Map, ...] = ()
