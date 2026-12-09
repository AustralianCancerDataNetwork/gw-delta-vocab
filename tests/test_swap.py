"""The compose step's swap: route a serving config to a built profile (03 TR-1.6, TR-16)."""

from pathlib import Path

import pytest
from oa_configurator import Resolver, load_stack_config

from gw_delta_vocab.adapters.layer_db import duckdb_file
from gw_delta_vocab.composition import maintenance
from gw_delta_vocab.composition.classification import shipped_classifications
from gw_delta_vocab.composition.plan import ProfileTarget
from gw_delta_vocab.composition.swap import check_serve_path, swap
from gw_delta_vocab.config import GwDeltaVocabConfig

DIGEST = "b" * 64


def _stack(tmp_path: Path):
    config_path = tmp_path / "build.toml"
    config_path.write_text(
        f"""
[connections.host]
dialect = "duckdb"
database_name = "{tmp_path / 'host.duckdb'}"

[databases.cdm_db]
kind = "cdm"
connection = "host"

[tools.gw_delta_vocab]
profiles_dir = "profiles"
serve_config = "serve.toml"
"""
    )
    config_path.chmod(0o600)
    stack = load_stack_config(config_path)
    return stack, Resolver(stack).resolve_database("cdm_db")


def _target(tmp_path: Path, digest: str = DIGEST) -> ProfileTarget:
    return ProfileTarget("duckdb", tmp_path / "profiles" / f"gwdv_p_default__{digest[:16]}.duckdb", "default", digest)


def _routed(config: Path) -> Path | None:
    database = Resolver(load_stack_config(config)).resolve_database("cdm_db")
    return duckdb_file(database.connection.url)


@pytest.fixture
def verified(monkeypatch):
    calls = []

    def fake_verify(config, target, lock_path, mapping):
        assert config.is_file() and mapping.read_bytes() == shipped_classifications().mapping
        calls.append(_routed(config))

    monkeypatch.setattr(maintenance, "verify", fake_verify)
    return calls


def test_swap_routes_the_serving_config_and_leaves_the_build_config(tmp_path, verified):
    stack, database = _stack(tmp_path)
    build_bytes = stack.loaded_path.read_bytes()
    serve = GwDeltaVocabConfig.validate_candidate(stack).serve_path
    target = _target(tmp_path)

    result = swap(stack, database, target, shipped_classifications(), serve)

    assert result.changed and result.serve_path == serve
    assert verified == [target.path]
    assert _routed(serve) == target.path
    assert _routed(stack.loaded_path) == tmp_path / "host.duckdb"
    assert stack.loaded_path.read_bytes() == build_bytes
    assert sorted(path.name for path in tmp_path.iterdir()) == ["build.toml", "serve.toml"]


def test_swap_is_idempotent_and_keeps_the_previous_config(tmp_path, verified):
    stack, database = _stack(tmp_path)
    serve = tmp_path / "serve.toml"
    first, second = _target(tmp_path), _target(tmp_path, "c" * 64)
    swap(stack, database, first, shipped_classifications(), serve)
    before = serve.read_bytes()

    again = swap(stack, database, first, shipped_classifications(), serve)
    assert not again.changed
    assert serve.read_bytes() == before
    assert len(verified) == 1

    swap(stack, database, second, shipped_classifications(), serve)
    assert _routed(serve) == second.path
    assert (tmp_path / "serve.toml.bak").read_bytes() == before


def test_failed_readiness_keeps_the_previous_route(tmp_path, monkeypatch, verified):
    stack, database = _stack(tmp_path)
    serve = tmp_path / "serve.toml"
    swap(stack, database, _target(tmp_path), shipped_classifications(), serve)
    before = serve.read_bytes()

    def failing_verify(*_args):
        raise ValueError("M4-VERIFY: exited 1.")

    monkeypatch.setattr(maintenance, "verify", failing_verify)
    with pytest.raises(ValueError, match="M4-VERIFY"):
        swap(stack, database, _target(tmp_path, "c" * 64), shipped_classifications(), serve)
    assert serve.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["build.toml", "serve.toml"]


def test_serve_path_must_be_a_sibling_and_not_the_build_config(tmp_path):
    build = tmp_path / "build.toml"
    with pytest.raises(ValueError, match="must not be the stack config"):
        check_serve_path(build, build)
    with pytest.raises(ValueError, match="must sit beside"):
        check_serve_path(tmp_path / "elsewhere" / "serve.toml", build)
    with pytest.raises(ValueError, match="loaded from a file"):
        check_serve_path(tmp_path / "serve.toml", None)
    (tmp_path / "real.toml").touch()
    (tmp_path / "serve.toml").symlink_to(tmp_path / "real.toml")
    with pytest.raises(ValueError, match="symbolic link"):
        check_serve_path(tmp_path / "serve.toml", build)
