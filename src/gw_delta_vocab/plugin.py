"""Compose the restricted Groundworkers plugin."""

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar

from groundworkers.plugins import (
    Command,
    CommandPlan,
    CommandStep,
    GroundworkersError,
    PluginContext,
    PluginLintDiagnostic,
    PluginLintReport,
    PluginLintSeverity,
    PluginReadinessResult,
    PluginSetupStep,
)
from oa_configurator import PackageConfigBase, ResolvedCDMDatabase

from gw_delta_vocab.adapters import LayerRegistry
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.service import GwDeltaVocabService
from gw_delta_vocab.serving import served_hash


def _compose_plan(_values: Mapping[str, object], config_path: str) -> CommandPlan:
    key = "gw_delta_vocab_compose"
    resource = f"gw-delta-vocab:{config_path}"
    command = Command((sys.executable, "-m", "gw_delta_vocab.setup_cli", "compose", "--config-path", config_path))
    return CommandPlan(key, (CommandStep(key, command, (resource,)),), (resource,))


@dataclass(frozen=True)
class GwDeltaVocabState:
    config: GwDeltaVocabConfig
    service: GwDeltaVocabService


class GwDeltaVocabPlugin:
    name = GwDeltaVocabConfig.tool_name
    config_cls: ClassVar[type[PackageConfigBase] | None] = GwDeltaVocabConfig

    setup_steps = (
        PluginSetupStep(
            key="gw_delta_vocab_compose",
            title="Compose vocabulary profile",
            purpose="Build the default DuckDB vocabulary profile and its vocabulary lock.",
            arguments=(),
            build_plan=_compose_plan,
        ),
    )

    def build(
        self, context: PluginContext, config: PackageConfigBase | None
    ) -> GwDeltaVocabState | None:
        if not isinstance(config, GwDeltaVocabConfig):
            return None

        registry = None
        if config.layer_db is not None:
            database = context.resolver.resolve_database(config.layer_db)
            if not isinstance(database, ResolvedCDMDatabase):
                raise TypeError("layer_db must reference a CDM database entry.")
            registry = LayerRegistry(database, config.state_schema)

        try:
            loaded = served_hash(config._config_path)
        except OSError:
            loaded = None
        return GwDeltaVocabState(config, GwDeltaVocabService(registry, config, loaded))

    def register(self, server: object, state: object) -> None:
        """Leave the Groundworkers tool registry untouched."""

    def lint_config(self, config: PackageConfigBase | None) -> PluginLintReport:
        """Check profile paths that the plugin can resolve from its own config."""
        diagnostics = []
        if isinstance(config, GwDeltaVocabConfig):
            from gw_delta_vocab.composition.swap import check_serve_path

            try:
                if config.serve_path is not None:
                    check_serve_path(config.serve_path, config._config_path)
            except GroundworkersError as exc:
                diagnostics.append(PluginLintDiagnostic(
                    "INVALID_SERVE_CONFIG", PluginLintSeverity.ERROR, str(exc), "serve_config"
                ))
        return PluginLintReport(plugin=self.name, diagnostics=tuple(diagnostics))

    def verify_readiness(self, state: object) -> PluginReadinessResult:
        if not isinstance(state, GwDeltaVocabState):
            raise TypeError("gw-delta-vocab received invalid plugin state.")
        return state.service.verify_readiness()


plugin = GwDeltaVocabPlugin()
