"""Shared fixtures for release validation against a real DuckDB query path."""

import os
import subprocess
import sysconfig
from pathlib import Path

import pytest

from gw_delta_vocab.adapters.host import open_host_view
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.descriptor import load_descriptor
from support.host import create_host

FIXTURES = Path(__file__).parent / "fixtures"
EXAMPLE_RELEASE = FIXTURES / "example-release"
EXAMPLE_DESCRIPTOR = FIXTURES / "example.delta.toml"


@pytest.fixture(scope="session")
def example_bundle():
    return OmopDeltaAdapter().load(EXAMPLE_RELEASE)


@pytest.fixture(scope="session")
def example_descriptor():
    return load_descriptor(EXAMPLE_DESCRIPTOR)


def make_stack(directory, *, layers=("TST",), seed=None, served=False, baseline=False):
    directory.mkdir(exist_ok=True)
    database = directory / "host.duckdb"
    path = directory / "build.toml"
    create_host(database, **(seed or {}))
    layer_list = ", ".join(f'"{value}"' for value in layers)
    serve = 'serve_config = "serve.toml"' if served else ""
    path.write_text(f"""
[tools.groundworkers]
cdm_db = "host"

[tools.omop_graph]
cdm_db = "host"

[connections.host]
dialect = "duckdb"
database_name = "{database.as_posix()}"

[connections.layers]
dialect = "duckdb"
database_name = "{(directory / 'layers.duckdb').as_posix()}"

[databases.host]
kind = "cdm"
connection = "host"

[databases.layers]
kind = "cdm"
connection = "layers"

[tools.gw_delta_vocab]
layer_db = "layers"
profiles_dir = "profiles"
{serve}

[tools.gw_delta_vocab.profiles.default]
layers = [{layer_list}]
""", encoding="utf-8")
    path.chmod(0o600)
    if baseline:
        result = subprocess.run(
            (str(Path(sysconfig.get_path("scripts")) / ("omop-config.exe" if os.name == "nt" else "omop-config")),
             "acknowledge-schema-migration", "--database", "host", "--reason", "test fixture"),
            env=os.environ | {"OA_CONFIG_PATH": str(path)}, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    return path


@pytest.fixture(scope="session")
def stack_path(tmp_path_factory):
    return make_stack(tmp_path_factory.mktemp("host-stack"))


@pytest.fixture
def host(stack_path):
    with open_host_view(stack_path) as reader:
        yield reader
