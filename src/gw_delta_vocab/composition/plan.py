"""Immutable data describing vocabulary composition, without SQL or file I/O."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from groundworkers.plugins import GroundworkersError

from gw_delta_vocab.composition.classification import ClassificationRow
from gw_delta_vocab.descriptor import Descriptor
from gw_delta_vocab.lock import (
    CONTRACT_VERSION,
    HostIdentity,
    LockedLayer,
    VectorIdentity,
    canonical_json,
)
from gw_delta_vocab.model import InstalledLayer

PROVENANCE_VERSION = "1.0"
DEFAULT_PROFILE = "default"

@dataclass(frozen=True)
class TableRecipe:
    table: str
    sources: tuple[str, ...]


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


@dataclass(frozen=True)
class ComposerVersions:
    graph: str
    composer: str
    configurator: str


@dataclass(frozen=True)
class CompositionPlan:
    profile: str
    host: HostIdentity
    layers: tuple[LockedLayer, ...]
    tables: tuple[TableRecipe, ...]
    derived_rows: DerivedRows

    def profile_hash(
        self, versions: ComposerVersions, classification_sha256: str, vector: VectorIdentity | None,
        embedded_layers: Sequence[str] = (),
    ) -> str:
        inputs = {
            "profile": self.profile,
            "host": asdict(self.host),
            "layers": [asdict(layer) for layer in self.layers],
            "tables": [recipe.table for recipe in self.tables],
            "composer_version": versions.composer,
            "configurator_version": versions.configurator,
            "omop_graph_version": versions.graph,
            "classification_sha256": classification_sha256,
            "vector": asdict(vector) if vector else None,
            "embedded_layers": list(embedded_layers),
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
    def vector_path(self) -> Path:
        return self.path.with_suffix(".vectors.duckdb")

    @property
    def lock_path(self) -> Path:
        return self.path.with_suffix(".vocab.lock.json")


def build_plan(
    profile: str,
    installed_layers: Sequence[InstalledLayer],
    descriptors: Mapping[tuple[str, str], Descriptor],
    host_identity: HostIdentity,
    tables: Sequence[str],
    *,
    relationship_names: Mapping[str, str] | None = None,
) -> CompositionPlan:
    names = relationship_names or {}
    locked = []
    provenance = []
    classification = []
    for record in installed_layers:
        descriptor = descriptors[record.key]
        role = descriptor.layer.default_role
        if role != "standard":
            raise GroundworkersError("INVALID_INPUT", f"{record.label} has role {role!r}. Compose requires the standard role.", target="profile")
        locked.append(
            LockedLayer(
                *record.key, role, record.bundle_sha256, record.descriptor_sha256,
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
                raise GroundworkersError("INVALID_INPUT", f"layer relationship {rid!r} is missing.", target="profile")
            classification.append(ClassificationRow(rid, names[rid], spec.kind, spec.subkind, spec.direction, spec.generalises))

    sources = ("base", *(row.schema for row in provenance))
    recipes = tuple(
        TableRecipe(name, sources) for name in sorted(tables) if name != "concept_ancestor"
    )
    return CompositionPlan(
        profile, host_identity, tuple(locked), recipes,
        DerivedRows(tuple(provenance), tuple(classification)),
    )
