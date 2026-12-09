"""The layer descriptor (``*.delta.toml``) a steward or engineer writes for a release."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from gw_delta_vocab.model import CUSTOM_CONCEPT_FLOOR

OverrideType = Literal[
    "concept_attr",
    "relationship_add_foreign",
    "relationship_deprecate",
    "ancestry",
    "synonym_foreign",
    "metadata",
]
HierarchyMode = Literal["flat", "tree", "grafted", "via_maps_to"]
Role = Literal["standard", "institutional", "mapping_source"]
ClosureDirection = Literal["down", "up"]
CONTRACT_VERSION = "2.1"


class DescriptorError(ValueError):
    """The descriptor file is missing, unreadable or does not match the schema."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LayerSection(_Strict):
    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    steward: str | None = None
    default_role: Role = "standard"


class NamespacesSection(_Strict):
    vocabulary_ids: tuple[str, ...] = ()
    concept_class_ids: tuple[str, ...] = ()
    relationship_ids: tuple[str, ...] = ()
    domain_ids: tuple[str, ...] = ()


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
        if low > high:
            raise ValueError("ids.range start must not exceed its end.")
        return self


class RelationshipClass(_Strict):
    kind: str
    subkind: str
    direction: ClosureDirection | None = None


class HierarchySection(_Strict):
    modes: tuple[HierarchyMode, ...] = ("flat",)
    extra: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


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
    ancestral: bool = False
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
    crosswalk_expected: bool = True


class OverridesSection(_Strict):
    allow: tuple[OverrideType, ...] = ()


class Caveat(_Strict):
    scope: str
    severity: Literal["info", "warn"] = "warn"
    text: str


class Descriptor(_Strict):
    model_config = ConfigDict(json_schema_extra={"contract_version": CONTRACT_VERSION})

    layer: LayerSection
    namespaces: NamespacesSection = NamespacesSection()
    ids: IdsSection
    relationship_classes: dict[str, RelationshipClass] = {}
    hierarchy: HierarchySection = HierarchySection()
    relationship_semantics: dict[str, RelationshipSemantics] = {}
    supersedes: SupersedesSection | None = None
    overrides: OverridesSection = OverridesSection()
    caveats: tuple[Caveat, ...] = ()

    @model_validator(mode="after")
    def _check_cross_references(self) -> Self:
        unknown = sorted(
            set(self.relationship_classes) - set(self.namespaces.relationship_ids)
        )
        if unknown:
            raise ValueError(
                "relationship_classes may only classify the layer's own relationship_ids; "
                f"not declared in namespaces: {', '.join(unknown)}."
            )
        return self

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


class LoadedDescriptor:
    """A parsed descriptor with the exact bytes it was read from."""

    def __init__(self, descriptor: Descriptor, text: str, path: Path | None) -> None:
        self.descriptor = descriptor
        self.text = text
        self.path = path

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def parse_descriptor(text: str, path: Path | None = None) -> LoadedDescriptor:
    where = str(path) if path is not None else "descriptor"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DescriptorError(f"{where} is not valid TOML: {exc}") from exc
    try:
        descriptor = Descriptor.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}: {error['msg']}"
            for error in exc.errors()
        )
        raise DescriptorError(
            f"{where} does not match the descriptor schema: {problems}"
        ) from exc
    return LoadedDescriptor(descriptor, text, path)


def load_descriptor(path: Path) -> LoadedDescriptor:
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as exc:
        raise DescriptorError(
            f"Cannot read descriptor {path}: {exc.strerror}."
        ) from exc
    return parse_descriptor(text, path)
