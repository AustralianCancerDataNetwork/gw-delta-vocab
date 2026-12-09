"""Plan, classification, executor and publication checks for M4."""

import json
from dataclasses import replace
from importlib.resources import files
from types import SimpleNamespace

import jsonschema
import pytest
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError

from gw_delta_vocab.adapters.layer_db import layer_connection
from gw_delta_vocab.adapters.omop_delta import sha256_file
from gw_delta_vocab.composition.bootstrap import check_no_wal, check_vocab_only
from gw_delta_vocab.composition.classification import (
    ClassificationRow,
    render_classifications,
    shipped_classifications,
)
from gw_delta_vocab.composition.compose import _build, _existing, profile_registry
from gw_delta_vocab.composition.dialect import DialectOps, Location
from gw_delta_vocab.composition.executor import (
    BaseHandle,
    Executor,
    ProfileOverrideError,
)
from gw_delta_vocab.composition.plan import (
    CompositionDescriptor,
    ProfileTarget,
    build_plan,
)
from gw_delta_vocab.composition.registry import ProfileRegistry
from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.install import InstalledLayer, LayerStore
from gw_delta_vocab.lock import HostIdentity, LockedLayer, VocabularyLock
from gw_delta_vocab.plugin import plugin

DIGEST = "a" * 64
IDENTITY = HostIdentity("test host", DIGEST)
LAYER = InstalledLayer("T", "1", "gwdv_l_t_1", "unused", DIGEST, DIGEST, "test host", 1, DIGEST, 0)
KEY = LAYER.key
MODELS = ("concept", "relationship", "concept_ancestor", "concept_relationship")


def _descriptor(role="standard"):
    return CompositionDescriptor.model_validate({
        "layer": {"id": "T", "version": "1", "default_role": role},
        "caveats": [
            {"scope": "concept", "text": "Concept caution"},
            {"scope": "layer", "text": "Layer caution"},
        ],
        # M4 can read an old installed descriptor because it uses stored ancestry.
        "relationship_semantics": {"Has part": {"closure": True}},
    })


def _plan(mode="materialise", tables=MODELS):
    return build_plan("default", (LAYER,), {KEY: _descriptor()}, IDENTITY, dict.fromkeys(tables, mode))


def test_plan_hash_orders_inputs_and_ignores_physical_locations():
    original = _plan()
    relocated = build_plan(
        "default", (replace(LAYER, schema_name="moved_schema", descriptor_toml="unused bytes"),),
        {KEY: _descriptor()}, IDENTITY, dict.fromkeys(reversed(MODELS), "materialise"),
    )
    assert original.tables[0].sources == ("base", LAYER.schema_name)
    assert original.derived_rows.concept_layer[0].caveat_ids == ("T@1:caveat:2",)
    assert original.profile_hash("5.0.0", DIGEST) == relocated.profile_hash("5.0.0", DIGEST)
    base = original.profile_hash("5.0.0", DIGEST)
    assert base != _plan("view").profile_hash("5.0.0", DIGEST)
    assert base != original.profile_hash("5.1.0", DIGEST)
    assert base != original.profile_hash("5.0.0", "b" * 64)
    changed_host = replace(original, host=replace(IDENTITY, cdm_file_sha256="b" * 64))
    assert base != changed_host.profile_hash("5.0.0", DIGEST)
    changed_layer = replace(original, layers=(replace(original.layers[0], ancestry_sha256="b" * 64),))
    assert base != changed_layer.profile_hash("5.0.0", DIGEST)


@pytest.mark.parametrize("role", ["institutional", "mapping_source"])
def test_plan_refuses_nonstandard_role(role):
    with pytest.raises(ValueError, match=r"M4-ROLE.*standard"):
        build_plan("default", (LAYER,), {KEY: _descriptor(role)}, IDENTITY, {})


def test_classification_inputs_bind_layer_id_name_and_class(tmp_path):
    base = shipped_classifications()
    row = ClassificationRow("Derived from", "Derived from (GBHI)", "Association", "Administrative")
    names = {"Derived from": "Derived from (GBHI)"}
    rendered = render_classifications(base, (row,), names)
    assert rendered.sha256 != base.sha256
    assert rendered == render_classifications(base, (row, row), names)
    location = tmp_path / "predclass"
    rendered.write(location)
    assert (location / "predicate_classification.csv").read_bytes() == base.classes
    assert (location / "predicate_mapping.csv").read_bytes().endswith(
        b"Association,Administrative,Derived from,Derived from (GBHI),,,,,\n"
    )
    with pytest.raises(ValueError, match="M4-CLASS-NAME"):
        render_classifications(base, (row,), {"Derived from": "Wrong name"})
    with pytest.raises(ValueError, match="M4-CLASS-PAIR"):
        render_classifications(base, (replace(row, subkind="Other"),), names)


def test_lock_schema_and_canonical_rebuild():
    contracts = files("gw_delta_vocab").joinpath("resources", "contracts")
    schema = json.loads(contracts.joinpath("vocab.lock.schema.json").read_bytes())
    validator = jsonschema.Draft202012Validator(schema)
    validator.check_schema(schema)
    for name in ("host-only", "host-gbhi", "hold"):
        content = contracts.joinpath("fixtures", f"{name}.vocab.lock.json").read_bytes()
        value = json.loads(content)
        validator.validate(value)
        assert value["contract_version"] == schema["contract_version"]
        if name != "hold":
            lock = VocabularyLock(
                value["profile"], value["profile_hash"], HostIdentity(**value["host"]),
                tuple(LockedLayer(**layer) for layer in value["layers"]),
                value["classification_sha256"],
            )
            assert lock.to_bytes() == content
            assert replace(lock).to_bytes() == content
    assert not validator.is_valid(value | {"classification_sha256": "invalid"})


def _tables(connection, schema: str, constrained: bool = False):
    prefix = f"{schema}."
    fk = f" REFERENCES {prefix}concept(concept_id)" if constrained else ""
    connection.exec_driver_sql(
        f"CREATE TABLE {prefix}concept (concept_id INTEGER PRIMARY KEY, code VARCHAR, name VARCHAR)"
    )
    connection.exec_driver_sql(
        f"CREATE TABLE {prefix}relationship (relationship_id VARCHAR PRIMARY KEY, concept_id INTEGER{fk})"
    )
    connection.exec_driver_sql(
        f"CREATE TABLE {prefix}concept_ancestor (ancestor_concept_id INTEGER{fk}, "
        f"descendant_concept_id INTEGER{fk}, PRIMARY KEY (ancestor_concept_id, descendant_concept_id))"
    )
    connection.exec_driver_sql(
        f"CREATE TABLE {prefix}concept_relationship (concept_id_1 INTEGER{fk}, concept_id_2 INTEGER{fk}, "
        "relationship_id VARCHAR, PRIMARY KEY (concept_id_1, concept_id_2, relationship_id))"
    )


def _insert_fixture(connection, base: str | None = "main"):
    schema = LAYER.schema_name
    if base is not None:
        connection.exec_driver_sql(f"INSERT INTO {base}.concept VALUES (1, 'base', NULL)")
    connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
    _tables(connection, schema)
    connection.exec_driver_sql(
        f"INSERT INTO {schema}.concept VALUES (1, 'base', NULL), (2, 'delta', 'Delta'), (3, 'rel', 'Added')"
    )
    connection.exec_driver_sql(f"INSERT INTO {schema}.relationship VALUES ('Added', 3)")
    connection.exec_driver_sql(f"INSERT INTO {schema}.concept_ancestor VALUES (1, 2)")
    connection.exec_driver_sql(f"INSERT INTO {schema}.concept_relationship VALUES (1, 2, 'Added')")


QUERIES = (
    "SELECT concept_id, name FROM {s}.concept WHERE concept_id = 2",
    "SELECT concept_id FROM {s}.concept WHERE code = 'base'",
    "SELECT concept_id FROM {s}.concept WHERE name = 'Delta'",
    "SELECT descendant_concept_id FROM {s}.concept_ancestor WHERE ancestor_concept_id = 1",
    "SELECT concept_id FROM {s}.relationship JOIN {s}.concept_relationship USING (relationship_id)",
)


def test_view_and_materialise_query_parity():
    with layer_connection(URL.create("duckdb", database=":memory:"), read_only=False) as connection:
        connection.exec_driver_sql("CREATE SCHEMA host")
        _tables(connection, "host")
        _insert_fixture(connection, "host")
        base = BaseHandle(Location("host"), in_place=False)
        layers = {LAYER.schema_name: Location(LAYER.schema_name)}
        results = []
        for mode, schema in (("view", "views"), ("materialise", "materialised")):
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
            Executor(DialectOps()).execute(connection, _plan(mode), base, Location(schema), layers)
            results.append([connection.exec_driver_sql(sql.format(s=schema)).all() for sql in QUERIES])
        assert results[0] == results[1] == [[(2, "Delta")], [(1,)], [(2,)], [(2,)], [(3,)]]


def test_materialised_recipe_creates_indexes():
    with layer_connection(URL.create("duckdb", database=":memory:"), read_only=False) as connection:
        connection.exec_driver_sql("CREATE SCHEMA host")
        _tables(connection, "host")
        _insert_fixture(connection, "host")
        plan = _plan(tables=("concept",))
        plan = replace(plan, tables=(replace(plan.tables[0], indexes=(("code",),)),))
        Executor(DialectOps()).execute(
            connection, plan, BaseHandle(Location("host"), False), Location("main"),
            {LAYER.schema_name: Location(LAYER.schema_name)},
        )
        assert connection.exec_driver_sql(
            "SELECT index_name FROM duckdb_indexes() WHERE table_name = 'concept'"
        ).all() == [("ix_concept_code",)]


def test_in_place_orders_relationship_concept_before_foreign_key():
    with layer_connection(URL.create("duckdb", database=":memory:"), read_only=False) as connection:
        _tables(connection, "main", constrained=True)
        _insert_fixture(connection)
        target = Location("main")
        Executor(DialectOps()).execute(
            connection, _plan(), BaseHandle(target, in_place=True), target,
            {LAYER.schema_name: Location(LAYER.schema_name)},
        )
        assert connection.exec_driver_sql("SELECT * FROM main.relationship").all() == [("Added", 3)]
        assert connection.exec_driver_sql("SELECT count(*) FROM main.concept").scalar_one() == 3
        with pytest.raises(IntegrityError, match="foreign key"):
            connection.exec_driver_sql("INSERT INTO main.relationship VALUES ('Dangling', 999)")


@pytest.mark.parametrize("override_name", ["different", ""])
def test_refuses_different_values_on_same_key(override_name):
    with layer_connection(URL.create("duckdb", database=":memory:"), read_only=False) as connection:
        _tables(connection, "main")
        _insert_fixture(connection)
        connection.exec_driver_sql(
            f"UPDATE {LAYER.schema_name}.concept SET name = ? WHERE concept_id = 1", (override_name,),
        )
        main = Location("main")
        with pytest.raises(ProfileOverrideError, match=r"M4-OVERRIDE concept:\(1,\)") as error:
            Executor(DialectOps()).execute(
                connection, _plan(), BaseHandle(main, True), main,
                {LAYER.schema_name: Location(LAYER.schema_name)},
            )
        assert error.value.finding.key == "(1,)"
        assert connection.exec_driver_sql("SELECT * FROM main.concept").all() == [(1, "base", None)]


def test_refuses_wal_and_clinical_tables(tmp_path):
    source = tmp_path / "base.duckdb"
    source.with_suffix(".duckdb.wal").touch()
    with pytest.raises(ValueError, match="M4-HOST-WAL"):
        check_no_wal(source)
    with layer_connection(URL.create("duckdb", database=":memory:"), read_only=False) as connection:
        connection.exec_driver_sql("CREATE TABLE person (person_id INTEGER)")
        with pytest.raises(ValueError, match=r"M4-HOST-TABLES.*main\.person"):
            check_vocab_only(connection, DialectOps())


def test_refuses_protected_files_and_hardlink_aliases(tmp_path):
    directory = tmp_path / "profiles"
    directory.mkdir()
    host = tmp_path / "host.duckdb"
    host.touch()
    layer_url = URL.create("duckdb", database=str(tmp_path / "layers.duckdb"))
    store = LayerStore(layer_url, "gwdv_state", (host,))
    with pytest.raises(ValueError, match="contains a host or layer_db file"):
        profile_registry(GwDeltaVocabConfig(profiles_dir=str(tmp_path)), store)
    (directory / "host-alias").hardlink_to(host)
    with pytest.raises(ValueError, match="contains a host or layer_db alias"):
        profile_registry(GwDeltaVocabConfig(profiles_dir=str(directory)), store)


def test_build_registry_supports_a_custom_state_schema(tmp_path):
    registry = ProfileRegistry(tmp_path, "gwdv_profile_builds")
    target = ProfileTarget("duckdb", tmp_path / "profile.duckdb", "default", DIGEST)
    lock = VocabularyLock("default", DIGEST, IDENTITY, (), DIGEST)
    with registry.locked_directory():
        registry.record(target, lock)
    record, = registry.records(DIGEST)
    assert record.profile == "default"
    assert record.lock_sha256 == lock.sha256


def test_refuses_unknown_target(tmp_path):
    target = ProfileTarget("duckdb", tmp_path / "unknown.duckdb", "default", DIGEST)
    target.path.touch()
    with pytest.raises(ValueError, match="M4-UNKNOWN"):
        _existing(ProfileRegistry(tmp_path, "gwdv_state"), target, VocabularyLock("default", DIGEST, IDENTITY, (), DIGEST))


def test_insert_failure_removes_build_and_state(tmp_path, monkeypatch):
    host = tmp_path / "host.duckdb"
    layer = tmp_path / "layers.duckdb"
    registry = ProfileRegistry(tmp_path / "outputs", "gwdv_state")
    with layer_connection(URL.create("duckdb", database=str(host)), read_only=False) as connection:
        _tables(connection, "main", constrained=True)
        connection.exec_driver_sql("INSERT INTO main.concept VALUES (1, 'base', NULL)")
    with layer_connection(URL.create("duckdb", database=str(layer)), read_only=False) as connection:
        _insert_fixture(connection, None)

    original_append = DialectOps.append
    seen = []

    def forced_failure(connection, target, rows):
        if target.name == "relationship":
            assert connection.exec_driver_sql("SELECT count(*) FROM main.concept").scalar_one() == 3
            seen.append(target.name)
            raise RuntimeError("forced mid-insert failure")
        return original_append(connection, target, rows)

    monkeypatch.setattr(DialectOps, "append", staticmethod(forced_failure))
    plan = replace(_plan(), host=HostIdentity("test host", sha256_file(host)))
    lock = VocabularyLock("default", DIGEST, plan.host, plan.layers, DIGEST)
    target = ProfileTarget("duckdb", registry.directory / "profile.duckdb", "default", DIGEST)
    layer_sha = sha256_file(layer)
    with registry.locked_directory(), pytest.raises(RuntimeError, match="forced mid-insert failure"):
        _build(SimpleNamespace(), registry, target, lock, plan, shipped_classifications(), host, layer, DialectOps(), 0)
    assert seen == ["relationship"]
    assert not list(registry.directory.iterdir())
    assert registry.records() == ()
    assert sha256_file(host) == plan.host.cdm_file_sha256
    assert sha256_file(layer) == layer_sha


def test_compose_setup_step_runs_cli(tmp_path):
    step, = plugin.setup_steps
    assert step.key == "gw_delta_vocab_compose"
    config = str(tmp_path / "stack.toml")
    plan = step.build_plan({}, config)
    command, = plan.steps
    assert command.command.argv[1:] == (
        "-m", "gw_delta_vocab.setup_cli", "compose", "--config-path", config,
    )
