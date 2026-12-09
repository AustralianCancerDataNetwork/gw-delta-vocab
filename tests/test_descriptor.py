"""Validation of the layer descriptor schema."""

from __future__ import annotations

import pytest

from bundle_builder import BASE_DESCRIPTOR
from gw_delta_vocab.descriptor import Descriptor, DescriptorError, parse_descriptor


def test_gbhi_descriptor_parses(gbhi_descriptor) -> None:
    d = gbhi_descriptor.descriptor
    assert d.layer_key == "GBHI@2.1"
    assert d.ids.range == (2071500001, 2071500999)
    assert d.ids.takes_over_block == "CVB PSYCHIATRY"
    assert d.hierarchy.modes == ("tree",)
    assert d.relationship_semantics["Has component"].closure is True
    assert d.relationship_semantics["Has component"].direction == "down"
    assert d.overrides.allow == ()
    assert len(gbhi_descriptor.sha256) == 64


def test_supersession_scope(gbhi_descriptor) -> None:
    d = gbhi_descriptor.descriptor
    assert d.supersession_covers("LOINC", "Survey", 43054915)
    assert not d.supersession_covers("LOINC", "Lab Test", 1)
    assert not d.supersession_covers("SNOMED", "Survey", 1)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (("2099000001, 2099000999", "1999000001, 2099000999"), "2,000,000,000"),
        (("2099000001, 2099000999", "2099000999, 2099000001"), "must not exceed"),
        (('id = "TST"', 'id = "TST"\ncolour = "blue"'), "colour"),
        (
            (
                "[ids]",
                '[relationship_classes]\n"Is a" = { kind = "Hierarchy", subkind = "Is a" }\n\n[ids]',
            ),
            "own relationship_ids",
        ),
        (('version = "1.0"', 'version = "1.0"\ndefault_role = "boss"'), "default_role"),
    ],
)
def test_invalid_descriptors_are_refused(change: tuple[str, str], message: str) -> None:
    with pytest.raises(DescriptorError, match=message):
        parse_descriptor(BASE_DESCRIPTOR.replace(*change))


def test_malformed_toml_is_refused() -> None:
    with pytest.raises(DescriptorError, match="not valid TOML"):
        parse_descriptor("[layer\n")


@pytest.mark.parametrize("direction", ["", ', direction = "sideways"'])
def test_closure_requires_a_direction(direction):
    text = BASE_DESCRIPTOR + (
        "\n[relationship_semantics]\n"
        f'"Has component" = {{ meaning = "whole has part", closure = true{direction} }}\n'
    )
    with pytest.raises(DescriptorError, match="direction"):
        parse_descriptor(text)


def test_descriptor_schema_exposes_version_two():
    assert Descriptor.model_json_schema()["contract_version"] == "2.1"
