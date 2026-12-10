# Contributing

Use Python 3.12 or later. Run `uv sync --locked --extra dev`, then `uv run ruff check`, `uv run ty check` and `uv run pytest`.

Add a focused regression test when changing an intake, validation or compose rule. The default suite builds its own DuckDB vocabulary and requires no configured provider. See [Tests and contracts](../docs/development/testing.md) for external integration tests and the contract owners.

Version numbers come from Git tags such as `v0.2.0`. Publishing is a separate, manually dispatched workflow for an existing release tag.
