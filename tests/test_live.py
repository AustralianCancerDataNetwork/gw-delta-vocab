"""Optional verification against a separately supplied host and release."""

import os
from pathlib import Path

import pytest

from gw_delta_vocab.adapters.host import open_host_view
from gw_delta_vocab.descriptor import load_descriptor
from gw_delta_vocab.setup_cli import load_bundle
from gw_delta_vocab.validate import validate


@pytest.mark.integration
def test_external_release():
    inputs = tuple(os.environ.get(f"GWDV_{key}") for key in ("HOST_CONFIG", "RELEASE", "DESCRIPTOR"))
    if not all(inputs):
        message = "Set GWDV_HOST_CONFIG, GWDV_RELEASE and GWDV_DESCRIPTOR for external validation."
        if os.environ.get("GWDV_REQUIRE_INTEGRATION") == "1":
            pytest.fail(message)
        pytest.skip(message)
    config, release, descriptor = map(Path, inputs)
    with open_host_view(config) as host:
        result = validate(load_bundle(release), load_descriptor(descriptor).descriptor, host)
    assert result.ok, result.as_dict()
