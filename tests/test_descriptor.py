"""Validation of the layer descriptor schema."""

from __future__ import annotations

import pytest

from gw_delta_vocab.descriptor import Descriptor, DescriptorError, parse_descriptor
from support.bundle_builder import BASE_DESCRIPTOR


def test_example_descriptor_parses(example_descriptor) -> None:
    d = example_descriptor.descriptor
    assert d.layer_key == "EXAMPLE@1.0"
    assert d.ids.range == (2099100001, 2099100999)
    assert d.ids.takes_over_block is None
    assert d.hierarchy.modes == ("tree",)
    assert d.relationship_semantics["Has component"].closure is True
    assert d.relationship_semantics["Has component"].direction == "down"
    assert d.overrides.allow == ()
    assert len(example_descriptor.sha256) == 64


def test_supersession_scope() -> None:
    d = parse_descriptor(BASE_DESCRIPTOR + '\n[supersedes]\nvocabulary_ids = ["HOST"]\nconcept_class_ids = ["Survey"]\n').descriptor
    assert d.supersession_covers("HOST", "Survey", 711)
    assert not d.supersession_covers("HOST", "Attribute", 1)
    assert not d.supersession_covers("OTHER", "Survey", 1)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (("2099000001, 2099000999", "1999000001, 2099000999"), "2,000,000,000"),
        (("2099000001, 2099000999", "2099000999, 2099000001"), "must not exceed"),
        (('id = "TST"', 'id = "TST"\ncolour = "blue"'), "colour"),
        (("[ids]", '[supersedes]\n\n[ids]'), "Supersession needs"),
        (("[ids]", '[overrides]\nallow = ["concept_attr"]\n\n[ids]'), "overrides.allow"),
        (("[ids]", '[namespaces]\nvocabulary_ids = ["TST"]\n\n[ids]'), "namespaces"),
        (("2099000999", "2147483648"), "signed 32-bit"),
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


def test_descriptor_schema_exposes_version_three():
    assert Descriptor.model_json_schema()["contract_version"] == "3.0"
