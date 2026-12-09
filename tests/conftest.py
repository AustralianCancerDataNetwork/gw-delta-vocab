"""Shared fixtures. Live tests run only with ``--live --live-config=<stack.toml>``."""

from __future__ import annotations

from pathlib import Path

import pytest

from gw_delta_vocab.adapters.host import SnapshotHostVocabView
from gw_delta_vocab.adapters.omop_delta import OmopDeltaAdapter
from gw_delta_vocab.descriptor import LoadedDescriptor, load_descriptor
from gw_delta_vocab.model import DeltaBundle

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
GBHI_RELEASE = PLUGIN_ROOT.parents[2] / "data/delta/GBHI Resources/GBHI Ontology/GBHI-2.1"
GBHI_DESCRIPTOR = GBHI_RELEASE.with_name(f"{GBHI_RELEASE.name}.delta.toml")
HOST_SNAPSHOT = Path(__file__).parent / "fixtures/host/datathon-gbhi-2.1.host.json"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--live", action="store_true", help="Run tests against a live host.")
    parser.addoption("--live-config", help="Stack config for --live tests.")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--live"):
        return
    skip = pytest.mark.skip(reason="needs --live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def gbhi_bundle() -> DeltaBundle:
    if not GBHI_RELEASE.is_dir():
        pytest.skip("The GBHI 2.1 release is not beside this plugin.")
    return OmopDeltaAdapter().load(GBHI_RELEASE)


@pytest.fixture(scope="session")
def gbhi_descriptor() -> LoadedDescriptor:
    if not GBHI_RELEASE.is_dir():
        pytest.skip("The GBHI 2.1 release and its descriptor are unavailable.")
    return load_descriptor(GBHI_DESCRIPTOR)


@pytest.fixture(scope="session")
def host() -> SnapshotHostVocabView:
    return SnapshotHostVocabView.from_file(HOST_SNAPSHOT)
