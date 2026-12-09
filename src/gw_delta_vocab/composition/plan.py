"""Immutable data describing vocabulary composition, without SQL or file I/O."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from gw_delta_vocab.composition.classification import ClassificationRow
from gw_delta_vocab.descriptor import Caveat, LayerSection, RelationshipClass
from gw_delta_vocab.install import InstalledLayer
from gw_delta_vocab.lock import (
    CONTRACT_VERSION,
    HostIdentity,
    LockedLayer,
    canonical_json,
)

PROVENANCE_VERSION = "1.0"
DEFAULT_PROFILE = "default"

TableMode = Literal["view", "materialise"]


class CompositionDescriptor(BaseModel):
    """Read the stored fields used by composition, including older descriptors."""

    model_config = ConfigDict(frozen=True)

    layer: LayerSection
    relationship_classes: dict[str, RelationshipClass] = {}
    caveats: tuple[Caveat, ...] = ()


@dataclass(frozen=True)
class TableRecipe:
    table: str
    sources: tuple[str, ...]
    mode: TableMode
    column_transforms: tuple[tuple[str, str], ...] = ()
    indexes: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class LayerProvenance:
    schema: str
    layer_id: str
    layer_version: str
    role: str
    caveat_ids: tuple[str, ...]


@dataclass(frozen=True)
class DerivedRows:
    concept_layer: tuple[LayerProvenance, ...]
    classification: tuple[ClassificationRow, ...]
    concept_override: tuple[()] = ()


@dataclass(frozen=True)
class CompositionPlan:
    profile: str
    host: HostIdentity
    layers: tuple[LockedLayer, ...]
    tables: tuple[TableRecipe, ...]
    derived_rows: DerivedRows

    def profile_hash(self, graph_version: str, classification_sha256: str) -> str:
        inputs = {
            "profile": self.profile,
            "host": asdict(self.host),
            "layers": [asdict(layer) for layer in self.layers],
            "table_modes": {recipe.table: recipe.mode for recipe in self.tables},
            "omop_graph_version": graph_version,
            "classification_sha256": classification_sha256,
            "lock_contract_version": CONTRACT_VERSION,
            "provenance_contract_version": PROVENANCE_VERSION,
        }
        return hashlib.sha256(canonical_json(inputs)).hexdigest()


@dataclass(frozen=True)
class ProfileTarget:
    backend: str
    path: Path
    profile: str
    profile_hash: str

    @property
    def short_hash(self) -> str:
        return self.profile_hash[:16]

    @property
    def lock_path(self) -> Path:
        return self.path.with_suffix(".vocab.lock.json")


def build_plan(
    profile: str,
    installed_layers: Sequence[InstalledLayer],
    descriptors: Mapping[tuple[str, str], CompositionDescriptor],
    host_identity: HostIdentity,
    table_modes: Mapping[str, TableMode],
    *,
    relationship_names: Mapping[str, str] | None = None,
) -> CompositionPlan:
    if profile != DEFAULT_PROFILE:
        raise ValueError("M4 supports only the default profile.")
    names = relationship_names or {}
    locked = []
    provenance = []
    classification = []
    for record in sorted(installed_layers, key=lambda layer: layer.key):
        descriptor = descriptors[record.key]
        role = descriptor.layer.default_role
        if role != "standard":
            raise ValueError(f"M4-ROLE: {record.label} has role {role!r}. M4 requires 'standard'.")
        locked.append(
            LockedLayer(
                *record.key, role, record.bundle_sha256, record.descriptor_sha256,
                record.ancestry_sha256,
            )
        )
        caveats = tuple(
            f"{record.label}:caveat:{index}"
            for index, caveat in enumerate(descriptor.caveats, 1)
            if caveat.scope == "layer"
        )
        provenance.append(LayerProvenance(record.schema_name, *record.key, role, caveats))
        for rid, spec in sorted(descriptor.relationship_classes.items()):
            if rid not in names:
                raise ValueError(f"M4-CLASS-NAME: layer relationship {rid!r} is missing.")
            classification.append(ClassificationRow(rid, names[rid], spec.kind, spec.subkind, spec.direction))

    sources = ("base", *(row.schema for row in provenance))
    recipes = tuple(
        TableRecipe(name, sources, mode) for name, mode in sorted(table_modes.items())
    )
    return CompositionPlan(
        profile, host_identity, tuple(locked), recipes,
        DerivedRows(tuple(provenance), tuple(classification)),
    )
