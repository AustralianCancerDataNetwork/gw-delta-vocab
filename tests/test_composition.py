"""Composition through installation, registry, subprocess verification and swap."""

import io
import json
from importlib.resources import files

import duckdb
import jsonschema

from conftest import make_stack
from gw_delta_vocab.files import sha256_file
from gw_delta_vocab.setup_cli import main
from support.bundle_builder import BASE_DESCRIPTOR, base_tables, edge, write_bundle
from support.host import FINDING, HOST_CHILD, HOST_LEAF, HOST_PARENT, LANGUAGE

A, B = 2099000001, 2099000002


def cli(stack, *args, expected=0):
    output = io.StringIO()
    result = main([*args, "--config-path", str(stack)], out=output)
    assert result == expected, output.getvalue()
    return output.getvalue()


def inputs(root, tables, suffix="", *, name="release"):
    descriptor = root / f"{name}.toml"
    descriptor.write_text(BASE_DESCRIPTOR + suffix, encoding="utf-8")
    return str(write_bundle(root / name, tables)), "--descriptor", str(descriptor)


def hierarchy(tables, parent, child):
    tables["CONCEPT_RELATIONSHIP_delta.csv"].extend([edge(parent, child, "Subsumes"), edge(child, parent, "Is a")])


def test_round_trip_applies_all_additive_overrides_and_supersession(tmp_path):
    stack = make_stack(tmp_path, baseline=True, served=True)
    host = tmp_path / "host.duckdb"
    original_host = sha256_file(host)
    tables = base_tables()
    tables["CONCEPT_RELATIONSHIP_delta.csv"] = [
        row for row in tables["CONCEPT_RELATIONSHIP_delta.csv"] if row[:2] != [A, A]
    ]
    hierarchy(tables, A, HOST_PARENT)
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [
        edge(HOST_CHILD, HOST_LEAF, "Concept replaced by"), edge(HOST_LEAF, HOST_CHILD, "Concept replaces"),
        edge(HOST_CHILD, B, "Maps to"), edge(B, HOST_CHILD, "Mapped from"),
    ]
    tables["CONCEPT_SYNONYM_delta.csv"] = [[HOST_LEAF, "Additional host synonym", LANGUAGE]]
    suffix = """
[overrides]
allow = ["ancestry", "relationship_add_foreign", "synonym_foreign"]

[overrides.vocabularies]
ancestry = ["HOST"]
relationship_add_foreign = ["HOST"]
synonym_foreign = ["HOST"]

[supersedes]
concept_ids = [701, 702]
"""
    args = inputs(tmp_path, tables, suffix)
    cli(stack, "install", *args)
    profile = json.loads(cli(stack, "compose", "--json"))
    assert {row["code"] for row in profile["findings"]} == {"HOST_CONCEPT_SUPERSEDED", "MAPS_TO_SELF_DERIVED"}
    with duckdb.connect(profile["path"], read_only=True) as db:
        assert db.execute("SELECT relationship_id FROM concept_relationship WHERE concept_id_1 = ? AND concept_id_2 = ? ORDER BY 1", [A, A]).fetchall() == [("Mapped from",), ("Maps to",)]
        assert db.execute("SELECT standard_concept FROM concept WHERE concept_id = ?", [HOST_PARENT]).fetchone() == ("S",)
        assert db.execute("SELECT standard_concept, invalid_reason FROM concept WHERE concept_id = ?", [HOST_CHILD]).fetchone() == (None, None)
        assert db.execute("SELECT concept_id_2 FROM concept_relationship WHERE concept_id_1 = ? AND relationship_id = 'Maps to'", [HOST_CHILD]).fetchall() == [(B,)]
        assert db.execute("SELECT count(*) FROM concept_relationship WHERE concept_id_1 = ? AND concept_id_2 = ? AND relationship_id = 'Concept replaced by'", [HOST_CHILD, HOST_LEAF]).fetchone() == (1,)
        assert db.execute("SELECT concept_synonym_name FROM concept_synonym WHERE concept_id = ?", [HOST_LEAF]).fetchone() == ("Additional host synonym",)
        assert db.execute("SELECT min_levels_of_separation FROM concept_ancestor WHERE ancestor_concept_id = ? AND descendant_concept_id = ?", [B, HOST_LEAF]).fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM concept_ancestor WHERE ancestor_concept_id = ? OR descendant_concept_id = ?", [HOST_CHILD, HOST_CHILD]).fetchone() == (0,)
        assert db.execute("SELECT min_levels_of_separation FROM concept_ancestor WHERE ancestor_concept_id = ? AND descendant_concept_id = ?", [A, HOST_LEAF]).fetchone() == (3,)
    assert sha256_file(host) == original_host
    lock = json.loads(open(profile["lock_path"], encoding="utf-8").read())
    schema = files("gw_delta_vocab").joinpath("resources/contracts/vocab.lock.schema.json")
    jsonschema.Draft202012Validator(json.loads(schema.read_text())).validate(lock)
    assert [row["id"] for row in lock["layers"]] == ["TST"]
    assert json.loads(cli(stack, "compose", "--json"))["already_built"]
    assert json.loads(cli(stack, "profiles", "--json"))[0]["served"]
    serving = (tmp_path / "serve.toml").read_text()
    assert "layer_db" in serving
    assert "serve_config" not in serving and "profiles_dir" not in serving


def test_host_upgrade_rebuilds_and_prune_keeps_served_build(tmp_path):
    stack = make_stack(tmp_path, baseline=True, served=True)
    tables = base_tables()
    hierarchy(tables, HOST_CHILD, A)
    cli(stack, "install", *inputs(tmp_path, tables))
    first = json.loads(cli(stack, "compose", "--json"))
    with duckdb.connect(str(tmp_path / "host.duckdb")) as db:
        db.execute("UPDATE concept_ancestor SET max_levels_of_separation = 4 WHERE ancestor_concept_id = ? AND descendant_concept_id = ?", [HOST_PARENT, HOST_CHILD])
    second = json.loads(cli(stack, "compose", "--json"))
    assert second["hash"] != first["hash"]
    with duckdb.connect(second["path"], read_only=True) as db:
        actual = db.execute("SELECT min_levels_of_separation, max_levels_of_separation FROM concept_ancestor WHERE ancestor_concept_id = ? AND descendant_concept_id = ?", [HOST_PARENT, A]).fetchone()
    assert actual == (2, 5)
    records = json.loads(cli(stack, "profiles", "--prune", "--keep", "0", "--json"))
    assert len(records) == 1 and records[0]["served"]


def test_compose_dry_run_and_supersession_rejects_out_of_scope_crosswalk(tmp_path):
    stack = make_stack(tmp_path, baseline=True)
    tables = base_tables()
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(HOST_CHILD, A, "Maps to"), edge(A, HOST_CHILD, "Mapped from")]
    rejected = inputs(tmp_path, tables, '\n[supersedes]\nconcept_ids = [701]\n', name="bad")
    report = json.loads(cli(stack, "install", *rejected, "--json", expected=1))
    assert any(row["code"] == "SUPERSESSION_OUT_OF_SCOPE" for row in report["findings"])
    cli(stack, "install", *inputs(tmp_path, base_tables()))
    preview = json.loads(cli(stack, "compose", "--dry-run", "--json"))
    assert preview["dry_run"]
    assert not (tmp_path / "profiles").exists()


def test_compose_refuses_unowned_serve_config(tmp_path):
    stack = make_stack(tmp_path, baseline=True, served=True)
    target = tmp_path / "serve.toml"
    target.write_text("# user-owned file\n")
    cli(stack, "compose", expected=2)
    assert target.read_text() == "# user-owned file\n"


def test_example_profile_derives_self_mappings_without_retiring_host_overlap(tmp_path):
    from conftest import EXAMPLE_DESCRIPTOR, EXAMPLE_RELEASE

    stack = make_stack(tmp_path, layers=("EXAMPLE",), baseline=True)
    cli(stack, "install", str(EXAMPLE_RELEASE), "--descriptor", str(EXAMPLE_DESCRIPTOR))
    profile = json.loads(cli(stack, "compose", "--json"))
    mapping, = [row for row in profile["findings"] if row["code"] == "MAPS_TO_SELF_DERIVED"]
    assert mapping["message"].startswith("Derived 6 self mapping")
    assert not any(row["code"] == "HOST_CONCEPT_SUPERSEDED" for row in profile["findings"])
    with duckdb.connect(profile["path"], read_only=True) as db:
        assert db.execute("SELECT standard_concept FROM concept WHERE concept_id = ?", [FINDING]).fetchone() == ("S",)
        assert db.execute("SELECT count(*) FROM concept_override").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM concept_ancestor a JOIN concept_layer l "
                          "ON a.descendant_concept_id = l.concept_id").fetchone() == (7,)


def test_via_maps_to_updates_both_relationship_directions(tmp_path):
    from support.bundle_builder import concept

    stack = make_stack(tmp_path, baseline=True)
    nonstandard = 2099000003
    tables = base_tables()
    tables["CONCEPT_delta.csv"].append(concept(nonstandard, "Parent source", standard=""))
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [
        edge(nonstandard, HOST_CHILD, "Maps to"), edge(HOST_CHILD, nonstandard, "Mapped from"),
    ]
    hierarchy(tables, nonstandard, A)
    args = inputs(tmp_path, tables, '\n[hierarchy]\nmodes = ["grafted", "via_maps_to"]\n')
    cli(stack, "install", *args)
    profile = json.loads(cli(stack, "compose", "--json"))
    with duckdb.connect(profile["path"], read_only=True) as db:
        assert db.execute("SELECT concept_id_2 FROM concept_relationship WHERE concept_id_1 = ? AND relationship_id = 'Is a'", [A]).fetchall() == [(HOST_CHILD,)]
        assert db.execute("SELECT concept_id_1 FROM concept_relationship WHERE concept_id_2 = ? AND relationship_id = 'Subsumes'", [A]).fetchall() == [(HOST_CHILD,)]
        assert db.execute("SELECT min_levels_of_separation FROM concept_ancestor WHERE ancestor_concept_id = ? AND descendant_concept_id = ?", [HOST_PARENT, A]).fetchone() == (2,)


def test_profile_key_conflict_after_host_upgrade(tmp_path):
    stack = make_stack(tmp_path, baseline=True)
    cli(stack, "install", *inputs(tmp_path, base_tables()))
    layer_store = tmp_path / "layers.duckdb"
    with duckdb.connect(str(layer_store), read_only=True) as db:
        schema = db.execute("SELECT schema_name FROM gwdv_state.layer").fetchone()[0]
        values = db.execute(f"SELECT * FROM {schema}.concept WHERE concept_id = ?", [A]).fetchone()
    with duckdb.connect(str(tmp_path / "host.duckdb")) as db:
        db.execute("INSERT INTO concept VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
        db.execute("UPDATE concept SET concept_name = 'Unrelated host concept' WHERE concept_id = ?", [A])
    result = json.loads(cli(stack, "compose", "--json", expected=1))
    assert {row["code"] for row in result["findings"]} == {"PROFILE_KEY_CONFLICT"}
    assert not list((tmp_path / "profiles").glob("gwdv_p_*"))


def test_compose_recovers_a_missing_lock_when_rebuild_is_requested(tmp_path):
    stack = make_stack(tmp_path, baseline=True)
    cli(stack, "install", *inputs(tmp_path, base_tables()))
    first = json.loads(cli(stack, "compose", "--json"))
    from pathlib import Path

    Path(first["lock_path"]).unlink()
    assert not json.loads(cli(stack, "profiles", "--json"))[0]["exists"]
    cli(stack, "compose", expected=2)
    rebuilt = json.loads(cli(stack, "compose", "--rebuild", "--json"))
    assert rebuilt["hash"] == first["hash"] and not rebuilt["already_built"]
    assert Path(rebuilt["lock_path"]).is_file()


def test_a_moved_profile_directory_is_reused_and_pruned(tmp_path):
    import shutil
    from pathlib import Path

    first_dir, moved_dir = tmp_path / "first", tmp_path / "moved"
    stack = make_stack(first_dir, baseline=True)
    cli(stack, "install", *inputs(first_dir, base_tables()))
    first = json.loads(cli(stack, "compose", "--json"))
    shutil.copytree(first_dir, moved_dir)
    moved = moved_dir / "build.toml"
    moved.write_text(moved.read_text().replace(first_dir.as_posix(), moved_dir.as_posix()))
    second = json.loads(cli(moved, "compose", "--json"))
    assert second["hash"] == first["hash"] and second["already_built"]
    assert Path(second["path"]).parent == moved_dir / "profiles"
    listed, = json.loads(cli(moved, "profiles", "--json"))
    assert listed["exists"] and Path(listed["path"]).parent == moved_dir / "profiles"
    cli(moved, "compose", "--rebuild")
    assert json.loads(cli(moved, "profiles", "--prune", "--keep", "0", "--json")) == []


def test_unrecorded_profile_files_are_rebuilt_and_pruned(tmp_path):
    from pathlib import Path

    stack = make_stack(tmp_path, baseline=True)
    cli(stack, "install", *inputs(tmp_path, base_tables()))
    first = json.loads(cli(stack, "compose", "--json"))
    registry = tmp_path / "profiles" / "profile_builds.duckdb"
    registry.unlink()
    assert "No built profiles" in cli(stack, "profiles")
    cli(stack, "compose", expected=2)
    rebuilt = json.loads(cli(stack, "compose", "--rebuild", "--json"))
    assert rebuilt["hash"] == first["hash"] and not rebuilt["already_built"]
    assert json.loads(cli(stack, "profiles", "--json"))[0]["exists"]
    registry.unlink()
    cli(stack, "profiles", "--prune", "--keep", "0")
    assert not Path(first["path"]).exists() and not Path(first["lock_path"]).exists()


SUPERSEDING = """
[overrides]
allow = ["relationship_add_foreign"]

[overrides.vocabularies]
relationship_add_foreign = ["HOST"]

[supersedes]
concept_ids = [702]
"""


def superseding_tables():
    tables = base_tables()
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(HOST_CHILD, B, "Maps to"), edge(B, HOST_CHILD, "Mapped from")]
    return tables


def test_profile_without_embedded_layers_serves_the_configured_vector_store(tmp_path):
    stack = make_stack(tmp_path, baseline=True, served=True, vectors=True, recipe="embed_layers = []")
    vectors = tmp_path / "vectors.duckdb"
    original = sha256_file(vectors)
    cli(stack, "install", *inputs(tmp_path, superseding_tables(), SUPERSEDING))
    profile = json.loads(cli(stack, "compose", "--json"))
    skipped, = [row for row in profile["findings"] if row["code"] == "EMBEDDINGS_SKIPPED"]
    assert skipped["key"] == "TST"
    assert "1 retired host concepts are not removed from the configured vector store" in skipped["message"]
    lock = json.loads(open(profile["lock_path"], encoding="utf-8").read())
    assert lock["vector"] is None and lock["embedded_layers"] == []
    assert lock["missing_embeddings"] == lock["standard_layer_concepts"] > 0
    from pathlib import Path

    assert not Path(profile["path"]).with_suffix(".vectors.duckdb").exists()
    assert sha256_file(vectors) == original
    serving = (tmp_path / "serve.toml").read_text()
    assert vectors.as_posix() in serving and "gwdv_profile_vectors" not in serving

    embedded = tmp_path / "embedded"
    default = make_stack(embedded, baseline=True, vectors=True)
    cli(default, "install", *inputs(embedded, superseding_tables(), SUPERSEDING))
    planned = json.loads(cli(default, "compose", "--dry-run", "--json"))
    assert not any(row["code"] == "EMBEDDINGS_SKIPPED" for row in planned["findings"])


def test_embed_layers_must_name_selected_layers():
    import pytest
    from pydantic import ValidationError

    from gw_delta_vocab.config import ProfileConfig

    assert ProfileConfig(layers=("A", "B", "C"), embed_layers=("C", "A")).embedded_layers == ("A", "C")
    assert ProfileConfig(layers=("A", "B")).embedded_layers == ("A", "B")
    with pytest.raises(ValidationError, match="does not select: B"):
        ProfileConfig(layers=("A",), embed_layers=("B",))


def test_compose_warns_when_the_profile_selects_no_installed_layer(tmp_path):
    stack = make_stack(tmp_path, layers=(), baseline=True)
    cli(stack, "install", *inputs(tmp_path, base_tables()))
    profile = json.loads(cli(stack, "compose", "--json"))
    warning, = [row for row in profile["findings"] if row["code"] == "PROFILE_HAS_NO_LAYERS"]
    assert warning["severity"] == "warning" and warning["message"].endswith("Installed layers: TST.")
