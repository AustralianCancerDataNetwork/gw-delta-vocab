"""Layer storage, immutable installation and DuckDB ownership guards."""

from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from oa_configurator import Role
from sqlalchemy.engine import URL

import gw_delta_vocab.install as installer
from gw_delta_vocab.descriptor import load_descriptor, parse_descriptor
from gw_delta_vocab.files import sha256_file
from gw_delta_vocab.install import LayerStore, LayerStoreError, install
from gw_delta_vocab.model import Severity
from gw_delta_vocab.setup_cli import load_bundle
from support.bundle_builder import BASE_DESCRIPTOR, base_tables, edge, write_bundle


@pytest.fixture
def target(tmp_path):
    return tmp_path / "layers.duckdb"


def _store(path: Path, *host_files: Path):
    return LayerStore(
        URL.create("duckdb", database=str(path)), "gwdv_state", host_files
    )


def test_install_stores_raw_ancestry_and_is_byte_identical_on_repeat(tmp_path, target, host):
    store = _store(target)
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    result = install(store, bundle, descriptor, host)
    assert result.report.ok
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute(f"SELECT count(*) FROM {result.layer.schema_name}.concept_ancestor").fetchone() == (0,)
        assert not db.execute("SELECT table_name FROM information_schema.tables WHERE table_name = 'structure_closure'").fetchall()
    before = sha256_file(target)
    assert install(store, bundle, descriptor, host).already_installed
    assert sha256_file(target) == before


def test_new_version_replaces_active_schema_and_uninstall_removes_it(tmp_path, target, host):
    store = _store(target)
    first = load_bundle(write_bundle(tmp_path / "first"))
    old = install(store, first, parse_descriptor(BASE_DESCRIPTOR), host).layer
    tables = base_tables()
    tables["VOCABULARY_delta.csv"][0][3] = "TST 1.1"
    second = load_bundle(write_bundle(tmp_path / "second", tables, manifest_fields={"release": "1.1"}))
    result = install(store, second, parse_descriptor(BASE_DESCRIPTOR.replace("1.0", "1.1")), host)
    assert result.report.ok
    assert store.layers() == (result.layer,)
    with duckdb.connect(str(target), read_only=True) as db:
        assert not db.execute("SELECT schema_name FROM information_schema.schemata WHERE schema_name = ?",
                              [old.schema_name]).fetchall()
    assert store.uninstall("TST") == result.layer
    assert store.layers() == ()
    assert store.uninstall("TST") is None


@pytest.mark.parametrize("changed", ["descriptor", "release"])
def test_refuses_different_content_under_the_same_version(
    tmp_path, target, host, changed
):
    original = load_bundle(write_bundle(tmp_path / "original"))
    file = tmp_path / "layer.delta.toml"
    file.write_text(BASE_DESCRIPTOR, newline="\n")
    descriptor = load_descriptor(file)
    store = _store(target)
    assert install(store, original, descriptor, host).layer is not None

    if changed == "descriptor":
        # The registry hash covers the exact descriptor bytes, including newline style.
        file.write_bytes(BASE_DESCRIPTOR.replace("\n", "\r\n").encode())
        descriptor = load_descriptor(file)
    else:
        tables = base_tables()
        tables["CONCEPT_delta.csv"][0][1] = "Updated concept name"
        original = load_bundle(write_bundle(tmp_path / "changed", tables))
    stored_layers = store.layers()
    before = sha256_file(target)
    assert install(store, original, descriptor, host).report.codes(Severity.ERROR) == {"LAYER_CONTENT_CONFLICT": 1}
    assert store.layers() == stored_layers
    assert sha256_file(target) == before


def test_stored_ranges_are_used_in_validation(tmp_path, target, host):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    store = _store(target)
    assert (
        install(store, bundle, parse_descriptor(BASE_DESCRIPTOR), host).layer
        is not None
    )
    other = parse_descriptor(BASE_DESCRIPTOR.replace('id = "TST"', 'id = "other"'))
    assert store.known_layers(other.descriptor)[0].key == "TST@1.0"
    result = install(store, bundle, other, host)
    assert result.report.codes(Severity.ERROR)["ID_RANGE_OVERLAPS_LAYER"] == 1
    assert len(store.layers()) == 1


@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
def test_refuses_protected_host_file(tmp_path, target, alias):
    host_db = tmp_path / "host.duckdb"
    duckdb.connect(str(host_db)).close()
    if alias == "direct":
        target = host_db
    elif alias == "symlink":
        target.symlink_to(host_db)
    else:
        target.hardlink_to(host_db)

    before = sha256_file(host_db)
    with pytest.raises(LayerStoreError, match="host CDM, vocab and vector files"):
        _store(target, host_db).target()
    assert sha256_file(host_db) == before


@pytest.mark.parametrize("stem", ["gwdv_state", "gwdv_state.v2"])
def test_refuses_file_stem_matching_schema(tmp_path, host, stem):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    target = tmp_path / f"{stem}.duckdb"
    with pytest.raises(LayerStoreError, match="filename stem matches a schema"):
        install(_store(target), bundle, parse_descriptor(BASE_DESCRIPTOR), host)
    assert not target.exists()


@pytest.mark.parametrize("schema", ["main", "foreign.gwdv_fake"])
def test_refuses_database_with_foreign_tables(target, schema):
    with duckdb.connect(str(target)) as connection:
        connection.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        connection.execute(f'CREATE TABLE "{schema}".foreign_table (id INTEGER)')
    before = sha256_file(target)
    with pytest.raises(LayerStoreError, match="tables outside gwdv_"):
        _store(target).layers()
    assert sha256_file(target) == before


def test_other_owned_schemas_are_allowed(target):
    with duckdb.connect(str(target)) as connection:
        connection.execute("CREATE SCHEMA gwdv_owned")
        connection.execute("CREATE TABLE gwdv_owned.example (id INTEGER)")
    assert _store(target).layers() == ()


def test_ancestry_cycle_records_refusal_without_creating_layer(tmp_path, target, host):
    tables = base_tables()
    a, b = 2099000001, 2099000002
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [
        edge(a, b, "Subsumes"),
        edge(b, a, "Is a"),
        edge(b, a, "Subsumes"),
        edge(a, b, "Is a"),
    ]
    bundle = load_bundle(write_bundle(tmp_path / "layer", tables))
    result = install(_store(target), bundle, parse_descriptor(BASE_DESCRIPTOR), host)
    assert result.report.codes(Severity.ERROR) == {"ANCESTRY_CYCLE": 1}
    assert _store(target).layers() == ()
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute("""
            SELECT code FROM gwdv_state.validation_finding WHERE severity = 'error'
        """).fetchall() == [("ANCESTRY_CYCLE",)]
        assert (
            db.execute("""
            SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'gwdv_l_%'
        """).fetchall()
            == []
        )


def test_failed_layer_load_rolls_back_final_schema(tmp_path, target, host, monkeypatch):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    store = _store(target)
    real_write = installer.write_layer_tables

    def fail_after_writing(*args, **kwargs):
        real_write(*args, **kwargs)
        raise LayerStoreError("simulated failure after data load")

    with monkeypatch.context() as patch:
        patch.setattr(installer, "write_layer_tables", fail_after_writing)
        with pytest.raises(LayerStoreError, match="simulated failure"):
            install(store, bundle, descriptor, host)
    assert store.layers() == ()
    with duckdb.connect(str(target), read_only=True) as connection:
        assert (
            connection.execute("""
            SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'gwdv%'
        """).fetchall()
            == []
        )
    assert install(store, bundle, descriptor, host).layer is not None


def test_protects_all_cdm_connections_and_role_files(tmp_path):
    def connection(file):
        return SimpleNamespace(url=URL.create("duckdb", database=str(tmp_path / file)))

    primary, configured_vocab, vocab, results, vector = (
        connection(file)
        for file in (
            "cdm.duckdb",
            "configured_vocab.duckdb",
            "routed_vocab.duckdb",
            "results.duckdb",
            "vector.duckdb",
        )
    )
    routes = {Role.PRIMARY: primary, Role.VOCAB: vocab, Role.RESULTS: results}
    app = SimpleNamespace(
        cdm_database=SimpleNamespace(
            connection=primary,
            vocab_connection=configured_vocab,
            connection_for_role=routes.__getitem__,
            connection_for_schema_tag=routes.__getitem__,
        ),
        vector_store=SimpleNamespace(database=SimpleNamespace(connection=vector)),
    )
    protected = installer.host_files(app)
    assert set(protected) == {
        Path(conn.url.database)
        for conn in (primary, configured_vocab, vocab, results, vector)
    }
    with pytest.raises(LayerStoreError, match="separate from the host"):
        _store(Path(results.url.database), *protected).target()


def test_already_installed_warns_when_host_version_changed(
    tmp_path, target, host, monkeypatch
):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    store = _store(target)
    installed = install(store, bundle, descriptor, host).layer
    before = sha256_file(target)
    monkeypatch.setattr(host, "vocabulary_version", lambda: "new vocabulary")
    result = install(store, bundle, descriptor, host)
    assert result.already_installed and result.layer == installed
    [warning] = [f for f in result.report.findings if f.code == "HOST_VOCABULARY_VERSION" and f.severity is Severity.WARNING]
    assert warning.severity is Severity.WARNING
    assert (
        installed.host_vocab_version in warning.message
        and "new vocabulary" in warning.message
    )
    assert sha256_file(target) == before


def test_refused_install_stores_findings_and_retry_replaces_them(
    tmp_path, target, host
):
    bad = load_bundle(
        write_bundle(
            tmp_path / "bad", manifest_patch={"CONCEPT_delta.csv": {"rows": 99}}
        )
    )
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    store = _store(target)
    assert install(store, bad, descriptor, host).layer is None
    assert store.layers() == ()
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute("SELECT status FROM gwdv_state.layer").fetchall() == []
        assert db.execute("""
            SELECT layer_id, version, code FROM gwdv_state.validation_finding WHERE severity='error'
        """).fetchall() == [("TST", "1.0", "ROW_COUNT_MISMATCH")]

    good = load_bundle(write_bundle(tmp_path / "good"))
    assert install(store, good, descriptor, host).layer is not None
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute("SELECT status FROM gwdv_state.layer").fetchall() == [
            ("installed",)
        ]
        assert db.execute("""
            SELECT count(*) FROM gwdv_state.validation_finding WHERE code='ROW_COUNT_MISMATCH'
        """).fetchone() == (0,)


def test_invalid_refusal_preserves_installed_validation_findings(
    tmp_path, target, host
):
    good = load_bundle(write_bundle(tmp_path / "good"))
    bad = load_bundle(
        write_bundle(
            tmp_path / "bad", manifest_patch={"CONCEPT_delta.csv": {"rows": 99}}
        )
    )
    store = _store(target)
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    assert install(store, good, descriptor, host).layer is not None
    before = sha256_file(target)
    result = install(store, bad, descriptor, host)
    assert result.report.codes(Severity.ERROR) == {"ROW_COUNT_MISMATCH": 1}
    assert sha256_file(target) == before


@pytest.mark.parametrize(
    "read_only", [True, False], ids=["writer-unavailable", "reader-also-unavailable"]
)
def test_refusal_returns_report_when_layer_database_is_locked(
    tmp_path, target, host, read_only
):
    duckdb.connect(str(target)).close()
    bad = load_bundle(
        write_bundle(
            tmp_path / "bad", manifest_patch={"CONCEPT_delta.csv": {"rows": 99}}
        )
    )
    before = sha256_file(target)
    with duckdb.connect(str(target), read_only=read_only):
        result = install(_store(target), bad, parse_descriptor(BASE_DESCRIPTOR), host)
    assert result.report.codes(Severity.ERROR) == {"ROW_COUNT_MISMATCH": 1}
    assert result.report.codes(Severity.WARNING)["REFUSAL_UNRECORDED"] == 1
    assert result.report.exit_code == 1
    assert sha256_file(target) == before


def test_record_refusal_checks_for_installed_layer_inside_write_transaction(
    tmp_path, target, host
):
    good = load_bundle(write_bundle(tmp_path / "good"))
    bad = load_bundle(
        write_bundle(
            tmp_path / "bad", manifest_patch={"CONCEPT_delta.csv": {"rows": 99}}
        )
    )
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    store = _store(target)
    installed = install(store, good, descriptor, host)
    report = installer.validate(bad, descriptor.descriptor, host)
    assert not report.ok

    store.record_refusal(store.target(), installed.layer.key, report)
    with duckdb.connect(str(target), read_only=True) as db:
        assert (
            db.execute("""
            SELECT code FROM gwdv_state.validation_finding WHERE severity = 'error'
        """).fetchall()
            == []
        )


def test_install_schema_conflict_is_reported_without_modifying_schema(tmp_path, target, host):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    schema = installer._layer_schema(descriptor.descriptor)
    with duckdb.connect(str(target)) as db:
        db.execute(f"CREATE SCHEMA {schema}")
    outcome = install(_store(target), bundle, descriptor, host)
    assert outcome.report.codes(Severity.ERROR) == {"LAYER_SCHEMA_CONFLICT": 1}
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute("SELECT schema_name FROM information_schema.schemata WHERE schema_name = ?",
                          [schema]).fetchone() == (schema,)
