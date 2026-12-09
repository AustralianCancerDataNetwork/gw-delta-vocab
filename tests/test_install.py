"""Layer storage, immutable installation and DuckDB ownership guards."""

from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from oa_configurator import Role
from sqlalchemy.engine import URL

import gw_delta_vocab.install as installer
from bundle_builder import BASE_DESCRIPTOR, base_tables, edge, write_bundle
from gw_delta_vocab.adapters.omop_delta import sha256_file
from gw_delta_vocab.descriptor import load_descriptor, parse_descriptor
from gw_delta_vocab.install import LayerStore, LayerStoreError, install
from gw_delta_vocab.model import Severity
from gw_delta_vocab.setup_cli import load_bundle
from test_ancestry import GBHI_ANCESTRY_HASH


@pytest.fixture
def target(tmp_path):
    return tmp_path / "layers.duckdb"


def _store(path: Path, *host_files: Path):
    return LayerStore(
        URL.create("duckdb", database=str(path)), "gwdv_state", host_files
    )


def test_gbhi_install_records_ancestry_structure_and_findings(
    target,
    gbhi_bundle,
    gbhi_descriptor,
    host,
):
    store = _store(target)
    result = install(store, gbhi_bundle, gbhi_descriptor, host)
    assert result.report.ok
    assert result.report.codes(Severity.WARN)["B-LINT-ORPHAN"] == 1
    assert result.layer.schema_name == "gwdv_l_gbhi_2_1"
    assert result.layer.ancestry_count == 429
    assert result.layer.ancestry_sha256 == GBHI_ANCESTRY_HASH
    assert result.layer.structure_count == 682
    assert store.layers() == (result.layer,)
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("""
            SELECT descriptor_toml, descriptor_sha256, bundle_sha256, source_path, status
            FROM gwdv_state.layer
        """).fetchone() == (
            gbhi_descriptor.text,
            gbhi_descriptor.sha256,
            gbhi_bundle.source.bundle_sha256,
            str(gbhi_bundle.source.path.resolve()),
            "installed",
        )
        assert connection.execute("""
            SELECT severity, finding_key FROM gwdv_state.validation_finding
            WHERE code = 'B-LINT-ORPHAN'
        """).fetchone() == ("warn", "24")
        assert connection.execute("""
            SELECT
                (SELECT count(*) FROM gwdv_l_gbhi_2_1.concept_ancestor),
                (SELECT count(*) FROM gwdv_l_gbhi_2_1.structure_closure),
                (SELECT count(*) FROM gwdv_l_gbhi_2_1.concept_synonym),
                (SELECT count(*) FROM gwdv_l_gbhi_2_1.provenance)
        """).fetchone() == (429, 682, 0, 4551)
        assert connection.execute("""
            SELECT count(*) FROM gwdv_l_gbhi_2_1.concept_ancestor
            WHERE ancestor_concept_id = 2071500001 AND descendant_concept_id <> 2071500001
        """).fetchone() == (0,)

    before = sha256_file(target)
    repeat = install(store, gbhi_bundle, gbhi_descriptor, host)
    assert repeat.already_installed and repeat.layer == result.layer
    assert sha256_file(target) == before


def test_structure_build_does_not_change_stored_ancestry(
    tmp_path,
    target,
    gbhi_bundle,
    gbhi_descriptor,
    host,
):
    disabled = parse_descriptor(
        gbhi_descriptor.text.replace("closure = true", "closure = false")
    )
    other_target = tmp_path / "ancestry_only.duckdb"
    with_structure = install(_store(target), gbhi_bundle, gbhi_descriptor, host)
    without_structure = install(_store(other_target), gbhi_bundle, disabled, host)
    assert (
        with_structure.layer.structure_count,
        without_structure.layer.structure_count,
    ) == (682, 0)

    sql = """
        SELECT * FROM gwdv_l_gbhi_2_1.concept_ancestor
        ORDER BY ancestor_concept_id, descendant_concept_id
    """
    with (
        duckdb.connect(str(target), read_only=True) as connection,
        duckdb.connect(str(other_target), read_only=True) as other,
    ):
        assert connection.execute(sql).fetchall() == other.execute(sql).fetchall()


@pytest.mark.parametrize("changed", ["descriptor", "release"])
def test_refuses_different_content_under_the_same_version(
    tmp_path, target, host, changed
):
    original = load_bundle(write_bundle(tmp_path / "original"))
    file = tmp_path / "layer.delta.toml"
    file.write_text(BASE_DESCRIPTOR)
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
    with pytest.raises(LayerStoreError, match=r"different content\. Use a new version"):
        install(store, original, descriptor, host)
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
    assert result.report.codes(Severity.ERROR)["B-RANGE-LAYER"] == 1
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


@pytest.mark.parametrize("stem", ["gwdv_state", "GWDV_L_TST_1_0", "gwdv_state.v2"])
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
    tables["CONCEPT_RELATIONSHIP_delta.csv"] = [
        edge(a, b, "Subsumes"),
        edge(b, a, "Is a"),
        edge(b, a, "Subsumes"),
        edge(a, b, "Is a"),
    ]
    bundle = load_bundle(write_bundle(tmp_path / "layer", tables))
    result = install(_store(target), bundle, parse_descriptor(BASE_DESCRIPTOR), host)
    assert result.report.codes(Severity.ERROR) == {"M3-ANC-CYCLE": 1}
    assert _store(target).layers() == ()
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute("""
            SELECT code FROM gwdv_state.validation_finding WHERE severity = 'error'
        """).fetchall() == [("M3-ANC-CYCLE",)]
        assert (
            db.execute("""
            SELECT schema_name FROM information_schema.schemata WHERE schema_name = 'gwdv_l_tst_1_0'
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


def test_schema_name_collision_leaves_existing_schema_intact(tmp_path, target, host):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    with duckdb.connect(str(target)) as connection:
        connection.execute("CREATE SCHEMA gwdv_l_tst_1_0")
    with pytest.raises(LayerStoreError, match="already exists"):
        install(_store(target), bundle, parse_descriptor(BASE_DESCRIPTOR), host)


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
    [warning] = [f for f in result.report.findings if f.code == "M3-HOST-VERSION"]
    assert warning.severity is Severity.WARN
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
        """).fetchall() == [("TST", "1.0", "A-ROWCOUNT")]

    good = load_bundle(write_bundle(tmp_path / "good"))
    assert install(store, good, descriptor, host).layer is not None
    with duckdb.connect(str(target), read_only=True) as db:
        assert db.execute("SELECT status FROM gwdv_state.layer").fetchall() == [
            ("installed",)
        ]
        assert db.execute("""
            SELECT count(*) FROM gwdv_state.validation_finding WHERE code='A-ROWCOUNT'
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
    assert result.report.codes(Severity.ERROR) == {"A-ROWCOUNT": 1}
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
    assert result.report.codes(Severity.ERROR) == {"A-ROWCOUNT": 1}
    assert result.report.codes(Severity.WARN)["M3-INSTALL-UNRECORDED"] == 1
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


def test_reads_ranges_from_pre_direction_installed_descriptors(tmp_path, target, host):
    descriptor = parse_descriptor(BASE_DESCRIPTOR)
    store = _store(target)
    bundle = load_bundle(write_bundle(tmp_path / "release"))
    assert install(store, bundle, descriptor, host).layer is not None
    historical = BASE_DESCRIPTOR + (
        '\n[relationship_semantics]\n"Has component" = { meaning = "whole has part", closure = true }\n'
    )
    with duckdb.connect(str(target)) as db:
        db.execute("UPDATE gwdv_state.layer SET descriptor_toml = ?", [historical])

    other = parse_descriptor(BASE_DESCRIPTOR.replace('id = "TST"', 'id = "other"'))
    [known] = store.known_layers(other.descriptor)
    assert known.key == "TST@1.0"
    assert known.id_range == descriptor.descriptor.ids.range
