# gw-delta-vocab

Build reproducible OMOP vocabulary profiles from a host vocabulary and selected delta releases. Run the `gw-delta-vocab` CLI with a Groundworkers stack configuration. Each build produces a DuckDB vocabulary database and a lock that records its inputs. Groundworkers can serve the built database, and the package includes a plugin for setup and readiness checks.

- [Understand vocabulary profiles](docs/concepts.md)
- [Build your first profile](docs/usage/first-profile.md)
- [Describe a release](docs/usage/authoring.md)
- [Operate a profile](docs/usage/operate.md)
- [Finding reference](docs/reference/findings.md)

Requires Python 3.12 or newer and Groundworkers 0.15 through 0.19 (`>=0.15,<0.20`). See the [setup guide](docs/usage/first-profile.md#before-you-start) for the DuckDB host requirements.

To preview the documentation from this checkout, run `uv sync --locked --extra docs` and then `uv run --locked --extra docs mkdocs serve`. For development commands and external integration inputs, see [Tests and contracts](docs/development/testing.md).
