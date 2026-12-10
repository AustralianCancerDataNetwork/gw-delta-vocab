# Tests and contracts

From the project checkout, install the development and documentation dependencies.

```bash
uv sync --locked --extra dev --extra docs
uv run --locked --extra dev --extra docs pytest
uv run --locked --extra dev --extra docs mkdocs build --strict
```

The default suite creates a synthetic DuckDB host and uses an original example release. Fixture concept IDs, names, relationships between concepts, and provenance are invented for testing. Keep externally sourced releases and host databases outside the repository and supply them through the integration test variables.

For an external release you have permission to use, set `GWDV_HOST_CONFIG`, `GWDV_RELEASE`, and `GWDV_DESCRIPTOR`. Run `uv run --locked --extra dev pytest -m integration`. Set `GWDV_REQUIRE_INTEGRATION=1` when missing inputs should fail the check.

Run `uv run --locked python scripts/update_finding_table.py` after updating finding guidance. CI checks that the generated reference matches the code and that the MkDocs site builds with strict validation.

| Contract | Owner | Verification |
| --- | --- | --- |
| Release descriptor, findings, and vocabulary lock | gw-delta-vocab | Descriptor, validation, and profile round-trip tests |
| OMOP rows and flag semantics | omop-alchemy | Routed DuckDB fixtures |
| Relationship classification | omop-graph | Classification validation and fresh-process profile verification |
| Stack routing and schema baseline | oa-configurator | Derived-config verification and baseline acknowledgements |
| Plugin readiness and setup entry points | Groundworkers | Entry-point, contract, and readiness tests |
