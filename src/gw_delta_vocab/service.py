"""Report readiness using the read-only layer registry."""

from dataclasses import dataclass

from groundworkers.plugins import (
    PluginReadinessField,
    PluginReadinessResult,
    PluginReadinessState,
)

from gw_delta_vocab.adapters import LayerRegistry, LayerRegistryUnavailable


@dataclass(frozen=True)
class GwDeltaVocabService:
    registry: LayerRegistry | None

    def verify_readiness(self) -> PluginReadinessResult:
        configured = self.registry is not None
        layers = "Unavailable"
        if self.registry is None:
            state = PluginReadinessState.WARNING
            summary = "Layer database is not configured."
            database = "Not configured"
        else:
            try:
                installed = self.registry.installed_layers()
            except LayerRegistryUnavailable as exc:
                state = PluginReadinessState.ERROR
                summary = str(exc)
                database = "Unavailable"
            else:
                state = PluginReadinessState.READY
                summary = "Layer database is reachable."
                database = "Reachable"
                layers = ", ".join(installed) or "None"

        return PluginReadinessResult(
            state=state,
            configured=configured,
            summary=summary,
            fields=(
                PluginReadinessField("layer_db", "Layer database", database, state),
                PluginReadinessField("installed_layers", "Installed layers", layers, state),
            ),
        )
