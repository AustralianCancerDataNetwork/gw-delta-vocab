"""Golden checks against an original synthetic OMOP release."""

from gw_delta_vocab.ancestry import build_ancestry
from gw_delta_vocab.closure import build_structure_closure
from gw_delta_vocab.model import Severity
from gw_delta_vocab.validate import validate
from support.host import FINDING


def test_example_validation_is_deterministic_without_explicit_self_maps(example_bundle, example_descriptor, host):
    descriptor = example_descriptor.descriptor
    report = validate(example_bundle, descriptor, host)
    assert report == validate(example_bundle, descriptor, host)
    assert report.ok
    assert report.codes(Severity.WARNING)["ATTRIBUTE_TARGET_STANDARD"] == 1
    duplicates = [row for row in report.findings if row.code == "DUPLICATE_HOST_NAME"]
    assert [(row.key, row.severity) for row in duplicates] == [(f"2099100003~{FINDING}", Severity.INFO)]


def test_example_ancestry_and_structure_are_distinct(example_bundle, example_descriptor, host):
    descriptor = example_descriptor.descriptor
    ancestry = build_ancestry(example_bundle, descriptor, host)
    root, group, observation, attribute = 2099100001, 2099100002, 2099100003, 2099100004
    assert {
        (row.ancestor_concept_id, row.descendant_concept_id, row.min_levels_of_separation, row.max_levels_of_separation)
        for row in ancestry.rows
    } == {
        (root, root, 0, 0), (group, group, 0, 0), (observation, observation, 0, 0), (attribute, attribute, 0, 0),
        (root, group, 1, 1), (group, observation, 1, 1), (root, observation, 2, 2),
    }
    assert {
        (row.whole_concept_id, row.part_concept_id, row.min_levels, row.max_levels)
        for row in build_structure_closure(example_bundle, descriptor, host)
    } == {(group, observation, 1, 1), (observation, attribute, 1, 1), (group, attribute, 2, 2)}
