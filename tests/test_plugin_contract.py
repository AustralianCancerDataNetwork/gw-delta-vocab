"""The wiring a new plugin most often gets wrong. Keep these tests."""

from __future__ import annotations

from importlib.metadata import entry_points

from groundworkers.plugins import GroundworkersPluginReadiness, lint_plugin_config
from oa_configurator import PackageConfigBase

from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.plugin import plugin

DISTRIBUTION = "gw-delta-vocab"


def test_entry_point_is_registered_and_loads_the_singleton() -> None:
    """An unbuilt class or a typo'd path fails silently at runtime, not here."""

    points = [
        ep
        for ep in entry_points(group="groundworkers.plugins")
        if ep.dist is not None and ep.dist.name == DISTRIBUTION
    ]
    assert len(points) == 1, "Expected exactly one groundworkers.plugins entry point."
    assert points[0].load() is plugin


def test_config_entry_point_is_registered() -> None:
    points = [
        ep
        for ep in entry_points(group="omop.config")
        if ep.dist is not None and ep.dist.name == DISTRIBUTION
    ]
    assert len(points) == 1
    assert points[0].load() is GwDeltaVocabConfig


def test_plugin_name_matches_config_tool_name() -> None:
    """Groundworkers rejects the plugin at startup when these disagree."""

    assert plugin.name == GwDeltaVocabConfig.tool_name


def test_plugin_satisfies_the_required_contract() -> None:
    """`GroundworkersPlugin` is not runtime_checkable, so check it by hand."""

    assert isinstance(plugin.name, str) and plugin.name
    assert callable(plugin.build)
    assert callable(plugin.register)
    assert plugin.config_cls is None or issubclass(plugin.config_cls, PackageConfigBase)


def test_plugin_satisfies_the_optional_readiness_protocol() -> None:
    assert isinstance(plugin, GroundworkersPluginReadiness)


def test_host_accepts_plugin_lint_report() -> None:
    report = lint_plugin_config(plugin, GwDeltaVocabConfig())
    assert report is not None
    assert report.valid
    assert report.diagnostics == ()
