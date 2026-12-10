"""Exercise the scaffold with a restricted resolver and an isolated DuckDB file."""

from pathlib import Path

import duckdb
import pytest
from groundworkers.plugins import (
    MappingContext,
    PluginConfigResolver,
    PluginReadinessState,
    RestrictedPluginContext,
)
from oa_configurator import ConfigurationError, Resolver, load_stack_config

from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.plugin import plugin


def build_state(tmp_path: Path, *, configured: bool):
    layer_db = tmp_path / "layers.duckdb"
    config_path = tmp_path / "stack.toml"
    layer_ref = 'layer_db = "layers"' if configured else ""
    config_path.write_text(
        f"""
[connections.layers_connection]
dialect = "duckdb"
database_name = "{layer_db.as_posix()}"

[databases.layers]
kind = "cdm"
connection = "layers_connection"

[tools.gw_delta_vocab]
{layer_ref}
state_schema = "gwdv_custom"
profiles_dir = "profiles"
"""
    )
    config_path.chmod(0o600)
    stack = load_stack_config(config_path)
    config = GwDeltaVocabConfig.validate_candidate(stack)
    context = RestrictedPluginContext(
        plugin_name=plugin.name,
        resolver=PluginConfigResolver(
            Resolver(stack),
            frozenset({"layers"}) if configured else frozenset(),
            _plugin_name=plugin.name,
        ),
        mapping_context=MappingContext(),
        knowledge_packs=None,
    )
    state = plugin.build(context, config)
    assert state is not None
    return state


def test_unconfigured_plugin_stays_alive(tmp_path: Path) -> None:
    state = build_state(tmp_path, configured=False)

    assert state.config.profiles_path == tmp_path / "profiles"

    result = plugin.verify_readiness(state)
    assert result.state is PluginReadinessState.UNCONFIGURED
    assert not result.configured


def test_missing_database_is_never_created(tmp_path: Path) -> None:
    state = build_state(tmp_path, configured=True)

    result = plugin.verify_readiness(state)
    assert result.state is PluginReadinessState.ERROR
    assert result.configured
    assert not (tmp_path / "layers.duckdb").exists()
    assert str(tmp_path) not in result.summary


def test_empty_database_is_ready_and_reader_releases_it(tmp_path: Path) -> None:
    state = build_state(tmp_path, configured=True)
    layer_db = tmp_path / "layers.duckdb"
    duckdb.connect(str(layer_db)).close()

    result = plugin.verify_readiness(state)
    assert result.state is PluginReadinessState.WARNING
    assert {field.key: field.value for field in result.fields} == {
        "layer_db": "Reachable",
        "installed_layers": "None",
        "served_profile": "No serve config",
    }

    with duckdb.connect(str(layer_db)) as connection:
        connection.execute("CREATE SCHEMA gwdv_custom")
        connection.execute(
            "CREATE TABLE gwdv_custom.layer (layer_id VARCHAR, version VARCHAR, status VARCHAR)"
        )
        connection.execute(
            "INSERT INTO gwdv_custom.layer VALUES "
            "('Z', '1.0', 'installed'), ('A', '2.0', 'staging'), ('A', '1.0', 'installed')"
        )

    result = plugin.verify_readiness(state)
    assert result.state is PluginReadinessState.WARNING
    assert {field.key: field.value for field in result.fields} == {
        "layer_db": "Reachable",
        "installed_layers": "A@1.0, Z@1.0",
        "served_profile": "No serve config",
    }


@pytest.mark.parametrize("schema", ["custom_state", "gwdv_", "GWDV_STATE", "gwdv_state;drop"])
def test_state_schema_outside_owned_prefix_is_rejected(tmp_path: Path, schema: str) -> None:
    config_path = tmp_path / "stack.toml"
    config_path.write_text(f'[tools.gw_delta_vocab]\nstate_schema = "{schema}"\n')
    config_path.chmod(0o600)

    with pytest.raises(ConfigurationError):
        GwDeltaVocabConfig.validate_candidate(load_stack_config(config_path))
