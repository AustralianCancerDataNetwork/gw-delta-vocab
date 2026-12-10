"""The layer descriptor (``*.delta.toml``) a steward or engineer writes for a release."""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from groundworkers.plugins import GroundworkersError
from omop_graph.extensions.relationship_classification import (
    HierarchyDirection,
    PredicateKind,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from gw_delta_vocab.model import CUSTOM_CONCEPT_FLOOR

OverrideType = Literal["relationship_add_foreign", "ancestry", "synonym_foreign"]
HierarchyMode = Literal["flat", "tree", "grafted", "via_maps_to"]
Role = Literal["standard", "institutional", "mapping_source"]
ClosureDirection = Literal["down", "up"]
CONTRACT_VERSION = "3.0"


class DescriptorError(GroundworkersError):
    """The descriptor file cannot be loaded."""

    def __init__(self, message: str, *, path: Path | None = None, missing: bool = False) -> None:
        super().__init__(
            "NOT_FOUND" if missing else "INVALID_INPUT", message,
            target=str(path) if path is not None else "descriptor", hint="Check the layer descriptor TOML.",
        )


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LayerSection(_Strict):
    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    steward: str | None = None
    default_role: Role = "standard"


class IdsSection(_Strict):
    range: tuple[int, int]
    takes_over_block: str | None = None

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        low, high = self.range
        if low < CUSTOM_CONCEPT_FLOOR:
            raise ValueError(
                f"ids.range must start at or above {CUSTOM_CONCEPT_FLOOR:,}."
            )
        if high > 2**31 - 1:
            raise ValueError("ids.range must fit signed 32-bit OMOP concept IDs.")
        if low > high:
            raise ValueError("ids.range start must not exceed its end.")
        return self


class RelationshipClassification(_Strict):
    kind: PredicateKind
    subkind: str
    direction: HierarchyDirection | None = None
    generalises: bool = False


class HierarchySection(_Strict):
    modes: tuple[HierarchyMode, ...] = ("flat",)
    extra: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_modes(self) -> Self:
        expectations = set(self.modes) - {"via_maps_to"}
        if len(expectations) > 1 or len(self.modes) != len(set(self.modes)):
            raise ValueError("Choose at most one of flat, tree and grafted, with optional via_maps_to.")
        if set(self.extra) & set(self.exclude):
            raise ValueError("A relationship cannot be both included and excluded.")
        return self


class RelationshipSemantics(_Strict):
    model_config = ConfigDict(
        json_schema_extra={
            "if": {"required": ["closure"], "properties": {"closure": {"const": True}}},
            "then": {
                "required": ["direction"],
                "properties": {"direction": {"enum": ["down", "up"]}},
            },
        }
    )

    meaning: str
    closure: bool = False
    direction: ClosureDirection | None = None

    @model_validator(mode="after")
    def _check_closure_direction(self) -> Self:
        if self.closure and self.direction is None:
            raise ValueError("closure = true requires direction = 'down' or 'up'.")
        return self


class SupersedesSection(_Strict):
    vocabulary_ids: tuple[str, ...] = ()
    concept_class_ids: tuple[str, ...] = ()
    concept_ids: tuple[int, ...] = ()

    @model_validator(mode="after")
    def _check_scope(self) -> Self:
        if self.concept_ids and not (self.vocabulary_ids or self.concept_class_ids):
            return self
        if (self.vocabulary_ids or self.concept_class_ids) and not self.concept_ids:
            return self
        raise ValueError("Supersession needs concept_ids or at least one vocabulary or concept class filter.")


class OverridesSection(_Strict):
    allow: tuple[OverrideType, ...] = ()
    vocabularies: dict[OverrideType, tuple[str, ...]] = {}

    @model_validator(mode="after")
    def _check_scopes(self) -> Self:
        if set(self.vocabularies) - set(self.allow):
            raise ValueError("An override vocabulary scope requires the same entry in overrides.allow.")
        if any(not scopes for scopes in self.vocabularies.values()):
            raise ValueError("Override vocabulary scopes must name at least one vocabulary.")
        return self

    def permits(self, kind: OverrideType, foreign_vocabs: Iterable[str | None] = ()) -> bool:
        if kind not in self.allow:
            return False
        scope = self.vocabularies.get(kind)
        if scope is None:
            return True
        names = tuple(foreign_vocabs)
        return bool(names) and all(name is not None and name in scope for name in names)


class Caveat(_Strict):
    scope: str
    severity: Literal["info", "warning"] = "warning"
    text: str


class Descriptor(_Strict):
    model_config = ConfigDict(json_schema_extra={"contract_version": CONTRACT_VERSION})

    layer: LayerSection
    ids: IdsSection
    relationship_classes: dict[str, RelationshipClassification] = {}
    hierarchy: HierarchySection = HierarchySection()
    relationship_semantics: dict[str, RelationshipSemantics] = {}
    supersedes: SupersedesSection | None = None
    overrides: OverridesSection = OverridesSection()
    caveats: tuple[Caveat, ...] = ()

    @property
    def layer_key(self) -> str:
        return f"{self.layer.id}@{self.layer.version}"

    def in_range(self, concept_id: int) -> bool:
        low, high = self.ids.range
        return low <= concept_id <= high

    def supersession_covers(
        self, vocabulary_id: str, concept_class_id: str, concept_id: int
    ) -> bool:
        """Whether a host concept lies inside the declared supersession scope."""
        scope = self.supersedes
        if scope is None:
            return False
        if scope.concept_ids:
            return concept_id in scope.concept_ids
        if scope.vocabulary_ids and vocabulary_id not in scope.vocabulary_ids:
            return False
        if scope.concept_class_ids and concept_class_id not in scope.concept_class_ids:
            return False
        return bool(scope.vocabulary_ids or scope.concept_class_ids)


@dataclass(frozen=True)
class LoadedDescriptor:
    """A parsed descriptor with the exact bytes it was read from."""

    descriptor: Descriptor
    text: str
    path: Path | None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def parse_descriptor(text: str, path: Path | None = None) -> LoadedDescriptor:
    where = str(path) if path is not None else "descriptor"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DescriptorError(f"{where} is not valid TOML: {exc}", path=path) from exc
    try:
        descriptor = Descriptor.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}: {error['msg']}"
            for error in exc.errors()
        )
        raise DescriptorError(
            f"{where} does not match the descriptor schema: {problems}", path=path
        ) from exc
    return LoadedDescriptor(descriptor, text, path)


def load_descriptor(path: Path) -> LoadedDescriptor:
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as exc:
        raise DescriptorError(
            f"Cannot read descriptor {path}: {exc.strerror}.", path=path, missing=True
        ) from exc
    except UnicodeError as exc:
        raise DescriptorError("Descriptor must use UTF-8.", path=path) from exc
    return parse_descriptor(text, path)
