"""GBHI goldens and additive hierarchy rules."""

import json
from dataclasses import asdict, replace
from datetime import date

import duckdb
import pytest
from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Relationship,
    Relationship,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from bundle_builder import BASE_DESCRIPTOR, write_bundle
from conftest import GBHI_RELEASE, HOST_SNAPSHOT, PLUGIN_ROOT
from gw_delta_vocab.adapters.host import (
    AncestorRow,
    HostConcept,
    SnapshotHostVocabView,
    SqlHostVocabView,
)
from gw_delta_vocab.ancestry import build_ancestry
from gw_delta_vocab.closure import HierarchyBuildError, build_structure_closure
from gw_delta_vocab.descriptor import (
    HierarchySection,
    RelationshipSemantics,
    parse_descriptor,
)
from gw_delta_vocab.model import DeltaBundle, SourceInfo
from gw_delta_vocab.reserved import KnownLayer
from gw_delta_vocab.setup_cli import load_bundle
from gw_delta_vocab.validate import validate

ROOT = 2071500011
MOCA_PANEL = 2071500001
MOCA_TOTAL = 2071500004
GBHI_ANCESTRY_HASH = "94f492d9a57a7456b0f54f2c390e984602b3cb3be67825762de5cf2bcf19c9f9"

A, B, C, D, E, F = range(2099000001, 2099000007)
H, H2, H3 = 1012735, 1029636, 1011980


def _concept(cid, standard="S", invalid=None):
    return Concept(concept_id=cid, standard_concept=standard, invalid_reason=invalid)


def _edge(parent, child, relationship="Subsumes", invalid=None):
    return Concept_Relationship(
        concept_id_1=parent,
        concept_id_2=child,
        relationship_id=relationship,
        invalid_reason=invalid,
        valid_start_date=date(2025, 1, 1),
        valid_end_date=date(2099, 12, 31),
    )


@pytest.fixture
def descriptor():
    return parse_descriptor(BASE_DESCRIPTOR).descriptor


@pytest.fixture
def graph(tmp_path):
    return DeltaBundle(
        source=SourceInfo(tmp_path, "omop_delta", None, {}),
        vocabulary=(),
        concept_class=(),
        concept=(
            _concept(A),
            _concept(B, "C"),
            _concept(C),
            _concept(D),
            _concept(E, None),
            _concept(F, "S", "D"),
        ),
        relationship=(),
        concept_relationship=(),
    )


def test_gbhi_ancestry_and_structure_match_golden(gbhi_bundle, gbhi_descriptor, host):
    descriptor = gbhi_descriptor.descriptor
    relationships = host.relationships()
    assert relationships["Subsumes"].defines_ancestry
    assert relationships["Panel contains"].defines_ancestry
    assert not any(
        relationships[name].defines_ancestry
        for name in (
            "Is a",
            "Contained in panel",
            "Has component",
            "Has method",
            "Has Answer",
        )
    )
    assert not any(row.is_ancestry_defining for row in gbhi_bundle.relationship)

    ancestry = build_ancestry(gbhi_bundle, descriptor, host)
    self_ids = {
        row.descendant_concept_id
        for row in ancestry.rows
        if row.ancestor_concept_id == row.descendant_concept_id
    }
    panels = {
        concept.concept_id
        for concept in gbhi_bundle.concept
        if concept.concept_class_id == "GBHI Panel"
    }
    assert len(self_ids) == 414
    assert len(ancestry.rows) == 429
    assert {r for r in ancestry.rows if r.ancestor_concept_id == ROOT} == {
        AncestorRow(ROOT, ROOT, 0, 0),
        *(AncestorRow(ROOT, cid, 1, 1) for cid in panels),
    }
    assert len(panels) == 15
    assert AncestorRow(MOCA_PANEL, MOCA_TOTAL, 1, 1) not in ancestry.rows
    assert not any(
        row.ancestor_concept_id == MOCA_PANEL
        and row.descendant_concept_id != MOCA_PANEL
        for row in ancestry.rows
    )
    deprecated = {c.concept_id for c in gbhi_bundle.concept if c.invalid_reason == "D"}
    assert deprecated.isdisjoint(
        cid
        for row in ancestry.rows
        for cid in (row.ancestor_concept_id, row.descendant_concept_id)
    )

    structure = build_structure_closure(gbhi_bundle, descriptor, host)
    assert len(structure) == 682
    assert {row.relationship_id for row in structure} == {"Has component"}
    assert build_ancestry(gbhi_bundle, descriptor, host) == ancestry
    assert ancestry.sha256 == GBHI_ANCESTRY_HASH
    assert gbhi_bundle.concept_ancestor is None

    sql = (
        PLUGIN_ROOT.parents[2] / "scripts/gbhi-sql/06_optional_composition_closure.sql"
    )
    with duckdb.connect() as connection:
        for table in ("concept", "concept_relationship"):
            filename = str(GBHI_RELEASE / f"{table.upper()}_delta.csv")
            connection.execute(
                f"CREATE TABLE {table} AS SELECT * FROM read_csv_auto(?)", [filename]
            )
        connection.execute(sql.read_text())
        golden = connection.execute(
            "SELECT * FROM gbhi_composition_closure ORDER BY whole_concept_id, part_concept_id"
        ).fetchall()
    assert [
        (r.whole_concept_id, r.part_concept_id, r.min_levels, r.max_levels)
        for r in structure
    ] == golden


def test_diamond_levels_and_invalid_rows(graph, descriptor, host):
    graph = replace(
        graph,
        concept_relationship=(
            _edge(A, B),
            _edge(A, C),
            _edge(B, D),
            _edge(C, D),
            _edge(A, D),
            _edge(A, E),
            _edge(A, F),
            _edge(D, A, invalid="D"),
        ),
    )
    result = build_ancestry(graph, descriptor, host).rows
    assert AncestorRow(A, D, 1, 2) in result
    assert AncestorRow(B, D, 1, 1) in result
    assert AncestorRow(C, D, 1, 1) in result
    assert {
        i
        for row in result
        for i in (row.ancestor_concept_id, row.descendant_concept_id)
    } == {
        A,
        B,
        C,
        D,
    }


@pytest.mark.parametrize(
    "hierarchy",
    [
        HierarchySection(),
        HierarchySection(extra=("Subsumes", "Is a")),
        HierarchySection(extra=("Is a",), exclude=("Subsumes",)),
    ],
)
def test_both_relationship_orientations_graft_to_host(tmp_path, descriptor, hierarchy):
    bundle = load_bundle(write_bundle(tmp_path / "grafted"))
    descriptor = descriptor.model_copy(update={"hierarchy": hierarchy})
    data = host_snapshot_with_ancestors()
    graph = replace(
        bundle,
        concept_relationship=(
            _edge(H, A),
            _edge(A, H, "Is a"),
            _edge(A, B),
            _edge(B, A, "Is a"),
        ),
    )
    assert validate(graph, descriptor, data).ok
    result = build_ancestry(graph, descriptor, data).rows
    assert AncestorRow(H, A, 1, 1) in result
    assert AncestorRow(H2, A, 2, 4) in result
    assert AncestorRow(H2, B, 3, 5) in result
    assert AncestorRow(H3, B, 4, 4) in result
    assert len([row for row in result if row.descendant_concept_id == B]) == 5


def host_snapshot_with_ancestors():
    data = json.loads(HOST_SNAPSHOT.read_text())
    for cid in (H, H2, H3):
        data["concepts"][str(cid)] = asdict(
            HostConcept(cid, f"Host {cid}", "Observation", "LOINC", "Survey", "S", None)
        )
    data["ancestors"] = [(H2, H, 1, 3), (H3, H, 2, 2), (H, H, 0, 0)]
    return SnapshotHostVocabView(data)


def test_layer_owned_relationship_flags_and_extra_orientation(graph, descriptor, host):
    relationships = (
        Relationship(
            relationship_id="Broader test",
            reverse_relationship_id="Narrower test",
            defines_ancestry="1",
        ),
        Relationship(
            relationship_id="Narrower test",
            reverse_relationship_id="Broader test",
            defines_ancestry="0",
        ),
    )
    graph = replace(
        graph,
        relationship=relationships,
        concept_relationship=(
            _edge(A, B, "Broader test"),
            _edge(B, A, "Narrower test"),
        ),
    )
    ancestry = build_ancestry(graph, descriptor, host)
    assert AncestorRow(A, B, 1, 1) in ancestry.rows

    hierarchy = HierarchySection(extra=("Narrower test",), exclude=("Broader test",))
    descriptor = descriptor.model_copy(update={"hierarchy": hierarchy})
    assert build_ancestry(graph, descriptor, host) == ancestry


def test_excluded_relationship_leaves_only_self_rows(graph, descriptor, host):
    graph = replace(graph, concept_relationship=(_edge(A, B), _edge(B, A, "Is a")))
    descriptor = descriptor.model_copy(
        update={"hierarchy": HierarchySection(exclude=("Subsumes",))}
    )
    assert build_ancestry(graph, descriptor, host).rows == tuple(
        AncestorRow(cid, cid, 0, 0) for cid in (A, B, C, D)
    )


def test_ancestry_cycle_has_explicit_error(graph, descriptor, host):
    graph = replace(graph, concept_relationship=(_edge(A, B), _edge(B, A)))
    with pytest.raises(HierarchyBuildError) as error:
        build_ancestry(graph, descriptor, host)
    assert error.value.code == "M3-ANC-CYCLE"


def test_structure_keeps_active_whole_part_only_and_reports_cycles(
    graph, descriptor, host
):
    descriptor = descriptor.model_copy(
        update={
            "relationship_semantics": {
                "Has component": RelationshipSemantics(
                    meaning="whole has part", closure=True, direction="down"
                ),
            }
        }
    )
    graph = replace(
        graph,
        concept_relationship=(
            _edge(A, B, "Has component"),
            _edge(B, A, "Component of"),
            _edge(B, C, "Has component"),
            _edge(C, A, "Has component", invalid="D"),
        ),
    )
    assert [
        (r.whole_concept_id, r.part_concept_id, r.min_levels)
        for r in build_structure_closure(graph, descriptor, host)
    ] == [(A, B, 1), (A, C, 2), (B, C, 1)]
    graph = replace(
        graph,
        concept_relationship=(
            *graph.concept_relationship,
            _edge(C, A, "Has component"),
        ),
    )
    with pytest.raises(HierarchyBuildError) as error:
        build_structure_closure(graph, descriptor, host)
    assert error.value.code == "M3-CLOSURE-CYCLE"


def test_preserves_eligible_shipped_ancestry(graph, descriptor, host):
    shipped = Concept_Ancestor(
        ancestor_concept_id=A,
        descendant_concept_id=B,
        min_levels_of_separation=2,
        max_levels_of_separation=3,
    )
    result = build_ancestry(
        replace(graph, concept_ancestor=(shipped,)), descriptor, host
    )
    assert AncestorRow(A, B, 2, 3) in result.rows


@pytest.mark.parametrize(
    "extra,reverse",
    [("Has component", "Component of"), ("Component of", "Has component")],
)
def test_extra_requires_an_ancestry_defining_reverse(
    gbhi_bundle, gbhi_descriptor, host, extra, reverse
):
    descriptor = gbhi_descriptor.descriptor.model_copy(
        update={"hierarchy": HierarchySection(extra=(extra,))}
    )
    report = validate(gbhi_bundle, descriptor, host)
    [finding] = [f for f in report.findings if f.code == "M3-ANC-RELATIONSHIP"]
    assert extra in finding.message and reverse in finding.message
    assert not report.ok
    with pytest.raises(HierarchyBuildError) as error:
        build_ancestry(gbhi_bundle, descriptor, host)
    assert error.value.code == "M3-ANC-RELATIONSHIP"


def test_inherited_host_ancestors_must_be_valid_and_standard_or_classification(
    graph, descriptor
):
    data = json.loads(HOST_SNAPSHOT.read_text())
    nonstandard, deprecated, classification = H2, H3, 43054915
    for cid, flag, invalid in (
        (H, "S", None),
        (nonstandard, None, None),
        (deprecated, "S", "D"),
        (classification, "C", None),
    ):
        data["concepts"][str(cid)] = asdict(
            HostConcept(
                cid, f"Host {cid}", "Observation", "LOINC", "Survey", flag, invalid
            )
        )
    data["ancestors"] = [
        (cid, H, 1, 1) for cid in (nonstandard, deprecated, classification)
    ]
    graph = replace(graph, concept_relationship=(_edge(H, A), _edge(A, H, "Is a")))
    ancestry = build_ancestry(graph, descriptor, SnapshotHostVocabView(data))
    assert {
        r.ancestor_concept_id for r in ancestry.rows if r.descendant_concept_id == A
    } == {
        A,
        H,
        classification,
    }


def test_validate_lists_hierarchy_edges_dropped_for_ineligible_and_other_layer_parents(
    tmp_path,
    descriptor,
    host,
):
    other_parent = 2098000001
    other = KnownLayer(
        "OTHER",
        "1",
        (other_parent, other_parent),
        concept_ids=frozenset({other_parent}),
    )
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    bundle = replace(
        bundle,
        concept_relationship=(
            _edge(H, A),
            _edge(A, H, "Is a"),
            _edge(other_parent, A),
            _edge(A, other_parent, "Is a"),
        ),
    )
    report = validate(bundle, descriptor, host, [other])
    assert report.ok
    [finding] = [f for f in report.findings if f.code == "M3-ANC-DROPPED"]
    assert finding.severity.value == "warn"
    assert f"{H} -> {A}" in finding.message and "ineligible" in finding.message
    assert (
        f"{other_parent} -> {A}" in finding.message
        and "another layer" in finding.message
    )


def test_validate_refuses_structure_closure_on_both_inverse_relationships(
    tmp_path, descriptor, host
):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = descriptor.model_copy(
        update={
            "relationship_semantics": {
                relationship_id: RelationshipSemantics(
                    meaning="component",
                    closure=True,
                    direction=direction,
                )
                for relationship_id, direction in (
                    ("Component of", "up"),
                    ("Has component", "down"),
                )
            }
        }
    )
    bundle = replace(
        bundle,
        concept_relationship=(
            _edge(A, B, "Has component"),
            _edge(B, A, "Component of"),
        ),
    )
    report = validate(bundle, descriptor, host)
    assert not report.ok
    [finding] = [f for f in report.findings if f.code == "M3-CLOSURE-RELATIONSHIP"]
    assert "Component of" in finding.message and "Has component" in finding.message
    assert "both" in finding.message


def test_validate_warns_if_excluded_inverse_leaves_forward_selected(
    tmp_path, descriptor, host
):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = descriptor.model_copy(
        update={"hierarchy": HierarchySection(exclude=("Is a",))}
    )
    report = validate(bundle, descriptor, host)
    assert report.ok
    [warning] = [f for f in report.findings if f.code == "M3-ANC-EXCLUDE"]
    assert warning.severity.value == "warn"
    assert "Is a" in warning.message and "Subsumes" in warning.message


@pytest.mark.parametrize(
    "forward,reverse,code",
    [
        ("Subsumes", "Is a", "M3-ANC-CYCLE"),
        ("Has component", "Component of", "M3-CLOSURE-CYCLE"),
    ],
)
def test_validate_detects_cycles_before_install(
    tmp_path, descriptor, host, forward, reverse, code
):
    bundle = load_bundle(write_bundle(tmp_path / "layer"))
    descriptor = descriptor.model_copy(
        update={
            "relationship_semantics": {
                "Has component": RelationshipSemantics(
                    meaning="whole has part", closure=True, direction="down"
                ),
            }
        }
    )
    bundle = replace(
        bundle,
        concept_relationship=(
            _edge(A, B, forward),
            _edge(B, A, reverse),
            _edge(B, A, forward),
            _edge(A, B, reverse),
        ),
    )
    assert validate(bundle, descriptor, host).codes()[code] == 1


def test_sql_host_ancestors_exclude_nonstandard_and_nonnull_invalid_flags():
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE SCHEMA vocab")
            connection.exec_driver_sql("""
                CREATE TABLE vocab.concept (
                    concept_id INTEGER, standard_concept VARCHAR, invalid_reason VARCHAR
                )
            """)
            connection.exec_driver_sql("""
                INSERT INTO vocab.concept VALUES
                (1, 'S', NULL), (2, 'C', NULL), (3, NULL, NULL), (4, 'S', 'D'), (5, 'S', '')
            """)
            connection.exec_driver_sql("""
                CREATE TABLE vocab.concept_ancestor (
                    ancestor_concept_id INTEGER, descendant_concept_id INTEGER,
                    min_levels_of_separation INTEGER, max_levels_of_separation INTEGER
                )
            """)
            connection.exec_driver_sql("""
                INSERT INTO vocab.concept_ancestor VALUES
                (1, 9, 1, 1), (2, 9, 2, 2), (3, 9, 3, 3), (4, 9, 4, 4), (5, 9, 5, 5)
            """)
        view = SqlHostVocabView(lambda: Session(engine))
        assert view.concept_ancestors_of([9]) == [
            AncestorRow(1, 9, 1, 1),
            AncestorRow(2, 9, 2, 2),
        ]
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "relationship_id,direction,source,target",
    [
        ("Regional part of", "up", B, A),
        ("Has component", "down", A, B),
    ],
)
def test_structure_uses_explicit_direction(
    graph, host, relationship_id, direction, source, target
):
    descriptor = parse_descriptor(
        BASE_DESCRIPTOR
        + (
            "\n[relationship_semantics]\n"
            f'"{relationship_id}" = {{ meaning = "composition", closure = true, direction = "{direction}" }}\n'
        )
    ).descriptor
    graph = replace(
        graph, concept_relationship=(_edge(source, target, relationship_id),)
    )
    [row] = build_structure_closure(graph, descriptor, host)
    assert (row.relationship_id, row.whole_concept_id, row.part_concept_id) == (
        relationship_id,
        A,
        B,
    )
