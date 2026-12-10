"""Hierarchy rules against the routed DuckDB vocabulary reader."""

from dataclasses import replace

from omop_alchemy.cdm.model.vocabulary import Concept_Ancestor

from gw_delta_vocab.ancestry import build_ancestry, build_profile_ancestry
from gw_delta_vocab.closure import build_structure_closure
from gw_delta_vocab.descriptor import parse_descriptor
from gw_delta_vocab.setup_cli import load_bundle
from gw_delta_vocab.validate import validate
from support.bundle_builder import (
    BASE_DESCRIPTOR,
    base_tables,
    concept,
    edge,
    write_bundle,
)
from support.host import HOST_CHILD, HOST_LEAF, HOST_PARENT

A, B, C, D = 2099000001, 2099000002, 2099000003, 2099000004


def rows(ancestry):
    return {
        (r.ancestor_concept_id, r.descendant_concept_id):
        (r.min_levels_of_separation, r.max_levels_of_separation)
        for r in ancestry.rows
    }


def hierarchy(tables, parent, child):
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(parent, child, "Subsumes"), edge(child, parent, "Is a")]


def layer(tmp_path, tables=None, extra=""):
    bundle = load_bundle(write_bundle(tmp_path, tables))
    return bundle, parse_descriptor(BASE_DESCRIPTOR + extra).descriptor


def test_diamond_levels(tmp_path, host):
    tables = base_tables()
    tables["CONCEPT_delta.csv"] += [concept(C, "Intermediate"), concept(D, "Leaf")]
    for parent, child in ((A, B), (A, C), (B, D), (C, D), (A, D)):
        hierarchy(tables, parent, child)
    bundle, descriptor = layer(tmp_path, tables)
    levels = rows(build_ancestry(bundle, descriptor, host))
    assert levels[A, D] == (1, 2)
    assert levels[D, D] == (0, 0)


def test_host_paths_extend_both_sides(tmp_path, host):
    tables = base_tables()
    for parent, child in ((HOST_PARENT, A), (A, B), (B, HOST_CHILD)):
        hierarchy(tables, parent, child)
    bundle, descriptor = layer(tmp_path, tables, '\n[overrides]\nallow = ["ancestry"]\n')
    paths = rows(build_ancestry(bundle, descriptor, host))
    assert paths[A, HOST_LEAF] == (3, 3)
    assert paths[HOST_PARENT, HOST_LEAF] == (4, 4)


def test_cycles_cross_host_even_after_a_reference_error(tmp_path, host):
    tables = base_tables()
    hierarchy(tables, HOST_CHILD, A)
    hierarchy(tables, A, HOST_PARENT)
    tables["VOCABULARY_delta.csv"][0][-1] = 987654
    bundle, descriptor = layer(tmp_path, tables, '\n[overrides]\nallow = ["ancestry"]\n')
    report = validate(bundle, descriptor, host)
    cycle, = [row for row in report.findings if row.code == "ANCESTRY_CYCLE"]
    assert all(str(cid) in cycle.message for cid in (HOST_PARENT, HOST_CHILD, A))
    assert any(row.code == "REFERENCE_MISSING" and row.table == "vocabulary"
               and row.key == "vocabulary_concept_id=987654" for row in report.findings)


def test_via_maps_to_resolves_unique_nonstandard_parent(tmp_path, host):
    tables = base_tables()
    tables["CONCEPT_delta.csv"].append(concept(C, "Non-standard parent", standard=""))
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(C, HOST_CHILD, "Maps to"), edge(HOST_CHILD, C, "Mapped from")]
    hierarchy(tables, C, A)
    bundle, descriptor = layer(tmp_path, tables, '\n[hierarchy]\nmodes = ["grafted", "via_maps_to"]\n')
    result = build_ancestry(bundle, descriptor, host)
    paths = rows(result)
    assert paths[HOST_CHILD, A] == (1, 1)
    assert paths[HOST_PARENT, A] == (2, 2)
    assert {(row.code, row.key) for row in result.findings} == {
        ("ANCESTRY_EDGE_REMAPPED", f"{C}>{A}"), ("ORPHAN_STANDARD_CONCEPT", str(B))
    }


def test_shipped_host_paths_are_compared_to_derived_paths(tmp_path, host):
    tables = base_tables()
    hierarchy(tables, HOST_CHILD, A)
    bundle, descriptor = layer(tmp_path, tables)
    bundle = replace(bundle, concept_ancestor=(Concept_Ancestor(
        ancestor_concept_id=HOST_PARENT, descendant_concept_id=A,
        min_levels_of_separation=5, max_levels_of_separation=5,
    ),))
    result = build_ancestry(bundle, descriptor, host)
    assert rows(result)[HOST_PARENT, A] == (2, 2)
    assert any(row.code == "ANCESTRY_SHIPPED_MISMATCH" for row in result.findings)


def test_joint_layers_can_close_a_cycle(tmp_path, host):
    first = base_tables()
    hierarchy(first, HOST_CHILD, A)
    hierarchy(first, A, 2099010001)
    bundle_a, descriptor_a = layer(tmp_path / "first", first, '\n[overrides]\nallow = ["ancestry"]\n')

    second = base_tables()
    second["VOCABULARY_delta.csv"] = [["ALT", "Alt", "", "1.0", 2099010900]]
    second["CONCEPT_delta.csv"] = [
        concept(2099010001, "Alt child", vocabulary="ALT"), concept(
            2099010900, "Alt metadata", vocabulary="Vocabulary", concept_class="Vocabulary",
            domain="Metadata", standard="",
        ),
    ]
    second["CONCEPT_RELATIONSHIP_delta.csv"] = []
    hierarchy(second, 2099010001, HOST_PARENT)
    descriptor_b = parse_descriptor(BASE_DESCRIPTOR.replace("TST", "ALT").replace("209900", "209901")
                                    + '\n[overrides]\nallow = ["ancestry"]\n').descriptor
    bundle_b = load_bundle(write_bundle(tmp_path / "second", second, manifest_fields={"vocabulary_id": "ALT"}))
    joint = build_profile_ancestry(((bundle_a, descriptor_a), (bundle_b, descriptor_b)), host)
    assert {row.code for row in joint.findings} == {"ANCESTRY_CYCLE"}


def test_structure_direction_and_cycle(tmp_path, host):
    tables = base_tables()
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(A, B, "Has component"), edge(B, A, "Component of")]
    descriptor_text = (
        '\n[relationship_semantics]\n"Component of" = { meaning = "structure", closure = true, direction = "up" }\n'
    )
    bundle, descriptor = layer(tmp_path / "valid", tables, descriptor_text)
    actual = build_structure_closure(bundle, descriptor, host)
    item, = actual
    assert (item.whole_concept_id, item.part_concept_id) == (A, B)
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(B, A, "Has component"), edge(A, B, "Component of")]
    bundle, _ = layer(tmp_path / "cycle", tables, descriptor_text)
    assert validate(bundle, descriptor, host).codes()["STRUCTURE_CYCLE"] == 1


def shipped(bundle, *rows_):
    return replace(bundle, concept_ancestor=tuple(
        Concept_Ancestor(
            ancestor_concept_id=a, descendant_concept_id=d,
            min_levels_of_separation=low, max_levels_of_separation=high,
        )
        for a, d, low, high in rows_
    ))


def test_shipped_override_rows_never_widen_levels(tmp_path, host):
    tables = base_tables()
    hierarchy(tables, A, HOST_CHILD)
    bundle, descriptor = layer(tmp_path, tables, '\n[overrides]\nallow = ["ancestry"]\n')
    result = build_ancestry(shipped(bundle, (A, HOST_CHILD, 3, 3), (A, HOST_LEAF, 2, 2)), descriptor, host)
    levels = rows(result)
    assert levels[A, HOST_CHILD] == (1, 1)
    assert levels[A, HOST_LEAF] == (2, 2)
    assert [(row.key, row.reason) for row in result.findings if row.code == "ANCESTRY_SHIPPED_MISMATCH"] == [
        (f"{A}>{HOST_CHILD}", "LEVELS"),
    ]


def test_unsupported_shipped_override_row_is_reported_not_used(tmp_path, host):
    bundle, descriptor = layer(tmp_path, base_tables(), '\n[overrides]\nallow = ["ancestry"]\n')
    result = build_ancestry(shipped(bundle, (A, HOST_LEAF, 2, 2)), descriptor, host)
    assert (A, HOST_LEAF) not in rows(result)
    finding, = (row for row in result.findings if row.code == "ANCESTRY_SHIPPED_MISMATCH")
    assert (finding.key, finding.reason) == (f"{A}>{HOST_LEAF}", "UNSUPPORTED")


def test_direct_shipped_override_row_declares_a_parent(tmp_path, host):
    bundle, descriptor = layer(tmp_path, base_tables(), '\n[overrides]\nallow = ["ancestry"]\n')
    result = build_ancestry(shipped(bundle, (A, HOST_CHILD, 1, 1)), descriptor, host)
    levels = rows(result)
    assert levels[A, HOST_CHILD] == (1, 1)
    assert levels[A, HOST_LEAF] == (2, 2)


def test_classification_parent_is_kept_with_via_maps_to(tmp_path):
    from conftest import make_stack
    from gw_delta_vocab.adapters.host import open_host_view
    from support.host import host_concept

    classification = 820
    stack = make_stack(tmp_path / "stack", seed={"extra_concepts": [host_concept(classification, standard="C")]})
    tables = base_tables()
    hierarchy(tables, classification, A)
    bundle, descriptor = layer(tmp_path / "release", tables, '\n[hierarchy]\nmodes = ["grafted", "via_maps_to"]\n')
    with open_host_view(stack) as host:
        result = build_ancestry(bundle, descriptor, host)
    assert rows(result)[classification, A] == (1, 1)
    assert not [row for row in result.findings if row.code.startswith("ANCESTRY_EDGE")]


def test_dropped_edges_carry_a_reason_and_suggestion(tmp_path, host):
    tables = base_tables()
    tables["CONCEPT_delta.csv"] += [concept(C, "Source parent", standard=""), concept(D, "Source child", standard="")]
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(C, A, "Maps to"), edge(A, C, "Mapped from")]
    hierarchy(tables, C, B)
    hierarchy(tables, A, D)
    bundle, descriptor = layer(tmp_path, tables)
    dropped = {
        row.key: row for row in build_ancestry(bundle, descriptor, host).findings
        if row.code == "ANCESTRY_EDGE_DROPPED"
    }
    parent = dropped[f"{C}>{B}"]
    assert (parent.reason, parent.severity.value, parent.table) == (
        "PARENT_NOT_STANDARD", "warning", "concept_relationship",
    )
    assert f"Maps to target {A}" in parent.message
    child = dropped[f"{A}>{D}"]
    assert (child.reason, child.severity.value) == ("CHILD_NOT_STANDARD", "info")


def test_remap_to_the_child_itself_is_dropped_not_a_cycle(tmp_path, host):
    tables = base_tables()
    tables["CONCEPT_delta.csv"].append(concept(C, "Source parent", standard=""))
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(C, A, "Maps to"), edge(A, C, "Mapped from")]
    hierarchy(tables, C, A)
    bundle, descriptor = layer(tmp_path, tables, '\n[hierarchy]\nmodes = ["tree", "via_maps_to"]\n')
    findings = build_ancestry(bundle, descriptor, host).findings
    assert "ANCESTRY_CYCLE" not in {row.code for row in findings}
    assert [row.reason for row in findings if row.code == "ANCESTRY_EDGE_DROPPED"] == ["PARENT_MAPS_TO_CHILD"]


def test_edge_to_the_superseded_concept_is_dropped_not_a_cycle(tmp_path, host):
    tables = base_tables()
    tables["CONCEPT_RELATIONSHIP_delta.csv"] += [edge(HOST_CHILD, B, "Maps to"), edge(B, HOST_CHILD, "Mapped from")]
    hierarchy(tables, HOST_CHILD, B)
    bundle, descriptor = layer(
        tmp_path, tables, '\n[overrides]\nallow = ["ancestry"]\n\n[supersedes]\nconcept_ids = [702]\n',
    )
    result = build_ancestry(bundle, descriptor, host)
    assert "ANCESTRY_CYCLE" not in {row.code for row in result.findings}
    assert result.retirements == ((HOST_CHILD, B),)
    assert [row.reason for row in result.findings if row.code == "ANCESTRY_EDGE_DROPPED"] == ["SUPERSEDED_ENDPOINT"]
    assert rows(result)[HOST_PARENT, B] == (1, 1)
