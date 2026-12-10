"""Report layer and profile readiness without opening a writer."""

import json
from dataclasses import dataclass

from groundworkers.plugins import (
    PluginReadinessField,
    PluginReadinessResult,
    PluginReadinessState,
)

from gw_delta_vocab.adapters import LayerRegistry, LayerRegistryUnavailable
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.files import sha256_file
from gw_delta_vocab.serving import served_hash, serving_database

Readiness = PluginReadinessState


@dataclass(frozen=True)
class GwDeltaVocabService:
    registry: LayerRegistry | None
    config: GwDeltaVocabConfig
    loaded_profile: str | None = None

    def _profile(self) -> tuple[str, Readiness, str]:
        from gw_delta_vocab.composition.registry import (
            ProfileRegistry,
            owned_profile_path,
        )

        route = self.config.serve_path
        directory = self.config.profiles_path
        try:
            if self.loaded_profile:
                route = self.config._config_path
                if route is None:
                    return "Unavailable", Readiness.ERROR, "The serving config path is missing."
                if served_hash(route) != self.loaded_profile:
                    return self.loaded_profile[:16], Readiness.WARNING, "Restart pending for the updated serve route."
                directory = serving_database(route).parent
            elif directory is None:
                return "Not configured", Readiness.WARNING, "No profile directory is configured."
            elif route is None:
                return "No serve config", Readiness.WARNING, "No profile is selected for serving."
            digest = served_hash(route)
            if digest is None or directory is None:
                return "Absent", Readiness.WARNING, "No generated serve configuration was found."
            registry = ProfileRegistry(directory.resolve(), self.config.state_schema)
            records = registry.records(digest)
            if len(records) != 1 or records[0].status != "built":
                return digest[:16], Readiness.ERROR, "The served profile has no completed build record."
            path = owned_profile_path(registry, records[0])
            lock = path.with_suffix(".vocab.lock.json")
            if not path.is_file() or not lock.is_file() or sha256_file(lock) != records[0].lock_sha256:
                return digest[:16], Readiness.ERROR, "The served profile file or matching lock is missing."
            data = json.loads(lock.read_bytes())
            if data.get("vector") and not path.with_suffix(".vectors.duckdb").is_file():
                return digest[:16], Readiness.ERROR, "The profile vector database is missing."
            missing = data.get("missing_embeddings", 0)
        except Exception:
            return "Unavailable", Readiness.ERROR, "Could not verify the served profile."
        if missing:
            return digest[:16], Readiness.WARNING, f"{int(missing)} standard layer concepts have no vectors."
        return digest[:16], Readiness.READY, "The served profile and lock match."

    def verify_readiness(self) -> PluginReadinessResult:
        """Check configured storage and the published route."""
        if self.registry is None:
            return PluginReadinessResult(
                state=Readiness.UNCONFIGURED, configured=False, summary="Layer database is not configured.",
            )
        try:
            installed = self.registry.installed_layers()
        except LayerRegistryUnavailable:
            return PluginReadinessResult(
                state=Readiness.ERROR, configured=True, summary="The layer database is unavailable.",
                fields=(PluginReadinessField("layer_db", "Layer database", "Unavailable", Readiness.ERROR),),
            )
        profile, state, summary = self._profile()
        fields = (
            PluginReadinessField("layer_db", "Layer database", "Reachable", Readiness.READY),
            PluginReadinessField("installed_layers", "Installed layers", ", ".join(installed) or "None", Readiness.READY),
            PluginReadinessField("served_profile", "Served profile", profile, state),
        )
        return PluginReadinessResult(state=state, configured=True, summary=summary, fields=fields)
