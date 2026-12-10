"""Typed, layout-independent model of one delta vocabulary release."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from groundworkers.plugins import PluginLintSeverity as Severity
from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Class,
    Concept_Relationship,
    Concept_Synonym,
    Domain,
    Drug_Strength,
    Relationship,
    Vocabulary,
)

from gw_delta_vocab.findings import FINDING_CODES, FindingCode

RELEASE_MODELS = {
    model.__tablename__: model
    for model in (
        Vocabulary, Concept_Class, Domain, Concept, Relationship,
        Concept_Relationship, Concept_Ancestor, Concept_Synonym, Drug_Strength,
    )
}


@dataclass(frozen=True)
class InstalledLayer:
    """Registry identity of one active, immutable release."""

    layer_id: str
    version: str
    schema_name: str
    descriptor_toml: str
    descriptor_sha256: str
    bundle_sha256: str
    host_vocab_version: str

    @property
    def key(self) -> tuple[str, str]:
        return self.layer_id, self.version

    @property
    def label(self) -> str:
        return f"{self.layer_id}@{self.version}"


#: Lowest concept_id OMOP reserves for site and community extensions.
CUSTOM_CONCEPT_FLOOR = 2_000_000_000


@dataclass(frozen=True, order=True)
class Finding:
    """One validation or intake result. Sorts by code, table, then key."""

    code: FindingCode
    severity: Severity
    table: str
    key: str
    message: str
    #: Machine-readable cause, for codes that cover several causes (a dropped edge).
    reason: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.code not in FINDING_CODES:
            raise ValueError(f"Unknown finding code: {self.code}")

    def as_dict(self) -> dict[str, str]:
        result = {
            "code": self.code,
            "severity": self.severity.value,
            "table": self.table,
            "key": self.key,
            "message": self.message,
        }
        if self.reason is not None:
            result["reason"] = self.reason
        return result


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
