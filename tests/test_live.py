"""GBHI against a live clone stack. Run with --live --live-config=<stack.toml>."""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
import sys
import sysconfig
from importlib.resources import files
from pathlib import Path

import jsonschema
import pytest
from groundworkers.app import load_plugin_readiness
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from oa_configurator import StackConfig, load_stack_config, save_stack_config
from sqlalchemy.engine import URL

from conftest import GBHI_DESCRIPTOR, GBHI_RELEASE
from gw_delta_vocab.adapters.host import open_host_config, open_host_view
from gw_delta_vocab.adapters.layer_db import duckdb_file, layer_connection
from gw_delta_vocab.adapters.omop_delta import sha256_file
from gw_delta_vocab.composition.dialect import DialectOps, Location
from gw_delta_vocab.composition.executor import OMOP_KEYS
from gw_delta_vocab.install import host_files
from gw_delta_vocab.model import Severity
from gw_delta_vocab.plugin import plugin
from gw_delta_vocab.setup_cli import main
from gw_delta_vocab.validate import validate
from test_ancestry import GBHI_ANCESTRY_HASH

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def live_config(request: pytest.FixtureRequest) -> Path:
    value = request.config.getoption("--live-config")
    if not value:
        pytest.fail("--live needs --live-config=<stack.toml>")
    return Path(value)


@pytest.fixture(scope="module")
def unchanged_host_files(live_config: Path):
    with open_host_config(live_config) as app:
        files = host_files(app)
    assert files, "Pass a DuckDB clone stack to the M3 live tests."
    before = {path: sha256_file(path) for path in files}
    yield
    assert {path: sha256_file(path) for path in files} == before


@pytest.fixture
def install_config(tmp_path: Path, live_config: Path):
    """Always use a new store; the input config may name an existing database."""
    stack = load_stack_config(live_config).model_dump()
    db_path = tmp_path / "gwdv.duckdb"
    stack["connections"]["gwdv_m3_test"] = {
        "dialect": "duckdb",
        "database_name": str(db_path),
    }
    stack["databases"]["gwdv_m3_test"] = {"kind": "cdm", "connection": "gwdv_m3_test"}
    stack["tools"][plugin.name] = {"layer_db": "gwdv_m3_test", "profiles_dir": "profiles"}
    config = save_stack_config(
        StackConfig.model_validate(stack), tmp_path / "install.toml"
    )
    yield config, db_path
    db_path.unlink(missing_ok=True)


async def _system_status(config: Path):
    command = shutil.which("groundworkers", path=sysconfig.get_path("scripts"))
    assert command is not None
    params = StdioServerParameters(
        command=command,
        args=["--config-path", str(config), "--transport", "stdio"],
    )
    async with (
        asyncio.timeout(30),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        result = await client.call_tool("system_status")
    assert not result.isError
    return result.structuredContent


def _cli(config: Path, *args: str) -> str:
    stream = io.StringIO()
    assert main([*args, "--config-path", str(config)], out=stream) == 0, (
        stream.getvalue()
    )
    return stream.getvalue()


def test_gbhi_against_live_host_matches_the_snapshot(
    live_config: Path,
    unchanged_host_files,
    gbhi_bundle,
    gbhi_descriptor,
    host,
) -> None:
    with open_host_view(live_config) as live:
        flags = live.relationships()
        assert [
            name
            for name in ("Panel contains", "Subsumes")
            if flags[name].defines_ancestry
        ] == [
            "Panel contains",
            "Subsumes",
        ]
        assert not any(
            flags[name].defines_ancestry
            for name in (
                "Is a",
                "Contained in panel",
                "Has component",
                "Has method",
                "Has Answer",
            )
        )
        assert {"Derived from", "Source of"}.isdisjoint(flags)
        report = validate(gbhi_bundle, gbhi_descriptor.descriptor, live)

    assert report.ok
    count = next(f for f in report.findings if f.code == "B-EXT-COUNT")
    assert (count.key, count.severity) == ("14", Severity.INFO)
    offline = validate(gbhi_bundle, gbhi_descriptor.descriptor, host)
    if report.host_vocabulary_version == offline.host_vocabulary_version:
        assert report.findings == offline.findings


def test_live_install_layers_and_groundworkers_readiness(
    install_config,
    unchanged_host_files,
) -> None:
    config, db_path = install_config
    args = (str(GBHI_RELEASE), "--descriptor", str(GBHI_DESCRIPTOR))
    assert "0 error" in _cli(config, "validate", *args)
    assert "GBHI@2.1 installed in gwdv_l_gbhi_2_1" in _cli(config, "install", *args)
    before = sha256_file(db_path)
    assert "GBHI@2.1 already installed" in _cli(config, "install", *args)
    assert sha256_file(db_path) == before
    listing = _cli(config, "layers")
    assert "GBHI  2.1  installed" in listing
    assert f"ancestry=429  hash={GBHI_ANCESTRY_HASH}" in listing

    status = asyncio.run(_system_status(config))
    assert status["overall"] == "healthy"
    plugins = status["components"]["plugins"]
    assert plugin.name in plugins["loaded"]
    assert plugins["tiers"][plugin.name] == "restricted"
    assert plugin.name not in plugins["issues"]
    readiness = load_plugin_readiness(str(config), plugin)
    assert readiness.ready
    assert {field.key: field.value for field in readiness.fields}[
        "installed_layers"
    ] == "GBHI@2.1"


def _fresh_cli(config: Path, *args: str) -> str:
    result = subprocess.run(
        (sys.executable, "-m", "gw_delta_vocab.setup_cli", *args, "--config-path", str(config)),
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _checksum(connection, table_name: str, where: str = ""):
    return connection.exec_driver_sql(
        f"SELECT count(*), sum(hash(t)::HUGEINT), bit_xor(hash(t)) FROM {table_name} t {where}"
    ).one()


def _compare_vocab_tables(connection, ops, layer: Location):
    host = ops.tables(connection, Location("main", "host"))
    layer_tables = ops.tables(connection, layer)
    expected = {
        "concept": 429, "concept_ancestor": 429, "concept_class": 3,
        "concept_relationship": 4122, "relationship": 2, "vocabulary": 1,
    }
    for name in sorted(OMOP_KEYS.keys() & host.keys()):
        host_data = f"host.main.{name}"
        layer_data = f"{layer.catalog}.{layer.schema}.{name}"
        profile_data = f"built.main.{name}"
        layer_count = (
            connection.exec_driver_sql(f"SELECT count(*) FROM {layer_data}").scalar_one()
            if name in layer_tables else 0
        )
        assert layer_count == expected.get(name, 0), name
        base = _checksum(connection, host_data)
        profile_count = connection.exec_driver_sql(f"SELECT count(*) FROM {profile_data}").scalar_one()
        assert profile_count == base[0] + layer_count, name
        where = ""
        if layer_count:
            key = host[name].key or OMOP_KEYS[name]
            same_key = " AND ".join(f"t.{col} IS NOT DISTINCT FROM l.{col}" for col in key)
            where = f"WHERE NOT EXISTS (SELECT 1 FROM {layer_data} l WHERE {same_key})"
        assert _checksum(connection, profile_data, where) == base, name
        print(f"{name}: {base[0]} / {layer_count} / {profile_count}; base checksum matched")


def _check_constraints_and_registry(connection):
    constraints = (
        "SELECT table_name, constraint_type, constraint_column_names, referenced_table "
        "FROM duckdb_constraints() WHERE database_name = ? AND schema_name = 'main' "
        "AND table_name NOT IN ('relationship_mapping', 'relationship_class', "
        "'concept_layer', 'concept_override', 'gwdv_profile') ORDER BY 1, 2, 3, 4"
    )
    assert connection.exec_driver_sql(constraints, ("host",)).all() == connection.exec_driver_sql(
        constraints, ("built",)
    ).all()
    sequences = (
        "SELECT schema_name, sequence_name, start_value, min_value, max_value, increment_by, cycle "
        "FROM duckdb_sequences() WHERE database_name = ?"
    )
    assert set(connection.exec_driver_sql(sequences, ("host",)).all()) == set(
        connection.exec_driver_sql(sequences, ("built",)).all()
    )
    registry = (
        "SELECT id, schema_tag, database_config_name, physical_schema, owner, reserved "
        "FROM {}.oa_configurator_provenance.schema_registry ORDER BY id"
    )
    assert connection.exec_driver_sql(registry.format("host")).all() == connection.exec_driver_sql(
        registry.format("built")
    ).all()
    acknowledgements = connection.exec_driver_sql(
        "SELECT schema_tag, reason FROM built.oa_configurator_provenance.schema_registry "
        "WHERE schema_tag IN ('primary', 'vocab', 'results')"
    ).all()
    assert len(acknowledgements) == 3
    assert all(reason.startswith("gw-delta-vocab profile ") for _, reason in acknowledgements)



def _check_profile_contents(host: Path, layer_db: Path, profile: Path, lock: dict) -> None:
    ops = DialectOps()
    url = URL.create("duckdb", database=":memory:")
    with layer_connection(url, read_only=False) as connection:
        for alias, path in (("host", host), ("built", profile), ("layers", layer_db)):
            ops.attach_read_only(connection, path, alias)
        _compare_vocab_tables(connection, ops, Location("gwdv_l_gbhi_2_1", "layers"))
        _check_constraints_and_registry(connection)
        assert connection.exec_driver_sql(
            "SELECT concept_name, vocabulary_id, standard_concept FROM built.main.concept "
            "WHERE concept_id = 2071500004"
        ).one() == ("Total score [MoCA]", "GBHI", "S")
        assert connection.exec_driver_sql(
            "SELECT layer_id, layer_version, role, target_scope, trust, CAST(caveat_ids AS VARCHAR) "
            "FROM built.main.concept_layer WHERE concept_id = 2071500004"
        ).one() == ("GBHI", "2.1", "standard", "standard", None, '["GBHI@2.1:caveat:1"]')
        assert connection.exec_driver_sql("SELECT count(*) FROM built.main.concept_layer").scalar_one() == 429
        assert connection.exec_driver_sql("SELECT count(*) FROM built.main.concept_override").scalar_one() == 0
        assert connection.exec_driver_sql(
            "SELECT profile_hash FROM built.main.gwdv_profile"
        ).scalar_one() == lock["profile_hash"]
        actual = connection.exec_driver_sql(
            "SELECT relationship_id, predicate_kind, predicate_subkind, direction, generalises "
            "FROM built.main.relationship_mapping WHERE relationship_id IN ('Derived from', 'Source of') "
            "ORDER BY relationship_id"
        ).all()
        assert actual == [
            ("Derived from", "Association", "Administrative", None, False),
            ("Source of", "Association", "Administrative", None, False),
        ]
        print(f"classification: {actual}")
        base_class_count = connection.exec_driver_sql(
            "SELECT count(*) FROM host.main.relationship_mapping"
        ).scalar_one()
        assert connection.exec_driver_sql(
            "SELECT count(*) FROM built.main.relationship_mapping"
        ).scalar_one() == base_class_count + 2
        assert connection.exec_driver_sql(
            "SELECT * FROM host.main.relationship_mapping EXCEPT ALL "
            "SELECT * FROM built.main.relationship_mapping"
        ).first() is None


def test_live_compose_gbhi(install_config, unchanged_host_files):
    config, layer_db = install_config
    with open_host_config(config) as app:
        host = duckdb_file(app.cdm_database.connection.url)
    assert host is not None
    installed = _fresh_cli(config, "install", str(GBHI_RELEASE), "--descriptor", str(GBHI_DESCRIPTOR))
    assert f"ancestry=429 hash={GBHI_ANCESTRY_HASH} structure=682" in installed
    layer_checksum = sha256_file(layer_db)

    output = _fresh_cli(config, "compose")
    print(output)
    directory = config.parent / "profiles"
    profile, = directory.glob("gwdv_p_default__*.duckdb")
    lock_path = profile.with_suffix(".vocab.lock.json")
    lock_bytes = lock_path.read_bytes()
    lock = json.loads(lock_bytes)
    schema = files("gw_delta_vocab").joinpath("resources", "contracts", "vocab.lock.schema.json")
    jsonschema.Draft202012Validator(json.loads(schema.read_bytes())).validate(lock)
    assert lock["host"]["cdm_file_sha256"] == sha256_file(host)
    assert lock["layers"][0]["ancestry_sha256"] == GBHI_ANCESTRY_HASH
    assert lock["layers"][0]["id"] == "GBHI"
    assert f"layers=GBHI@2.1  lock={sha256_file(lock_path)}" in _fresh_cli(config, "profiles")
    _check_profile_contents(host, layer_db, profile, lock)

    stats = {path: path.stat() for path in directory.iterdir()}
    repeated = _fresh_cli(config, "compose")
    assert f"{lock['profile_hash'][:16]} already built" in repeated
    assert lock_path.read_bytes() == lock_bytes
    assert {path: path.stat() for path in directory.iterdir()}.keys() == stats.keys()
    for path, before in stats.items():
        after = path.stat()
        assert (after.st_mtime_ns, after.st_ino, after.st_size) == (
            before.st_mtime_ns, before.st_ino, before.st_size,
        )

    stack = load_stack_config(config).model_dump()
    stack["tools"][plugin.name]["profiles_dir"] = "rebuilt"
    other = save_stack_config(StackConfig.model_validate(stack), config.parent / "rebuild.toml")
    assert f"{lock['profile_hash'][:16]} built" in _fresh_cli(other, "compose")
    assert (other.parent / "rebuilt" / lock_path.name).read_bytes() == lock_bytes
    assert sha256_file(layer_db) == layer_checksum
    print(f"profile hash {lock['profile_hash']}; lock SHA-256 {sha256_file(lock_path)}")
