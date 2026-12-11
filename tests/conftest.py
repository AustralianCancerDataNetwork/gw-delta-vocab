"""Shared fixtures for release validation against a real DuckDB query path."""

import os
import subprocess
import sysconfig
from pathlib import Path

import duckdb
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


VECTOR_STORE = """
embedding_model_name = "embedder"
vector_store_name = "vectors"

[connections.vectors]
dialect = "duckdb"
database_name = "{path}"

[databases.vectors]
kind = "generic"
connection = "vectors"

[providers.local]
provider = "ollama"
base_url = "http://localhost:11434"

[models.embedder]
provider = "local"
model = "test-embedder:1"
embedding_dim = 8
embeddings = true

[vector_stores.vectors]
backend_type = "duckdbvss"
database = "vectors"
"""


def make_stack(directory, *, layers=("TST",), seed=None, served=False, baseline=False, vectors=False, recipe=""):
    directory.mkdir(exist_ok=True)
    database = directory / "host.duckdb"
    path = directory / "build.toml"
    create_host(database, **(seed or {}))
    layer_list = ", ".join(f'"{value}"' for value in layers)
    serve = 'serve_config = "serve.toml"' if served else ""
    vector_store = VECTOR_STORE.format(path=(directory / "vectors.duckdb").as_posix()) if vectors else ""
    if vectors:
        duckdb.connect(str(directory / "vectors.duckdb")).close()
    path.write_text(f"""
[tools.groundworkers]
cdm_db = "host"

{vector_store}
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
{recipe}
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
