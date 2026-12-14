# Build your first profile

Use a review build to inspect how an approved release fits the host before routing a service to the resulting vocabulary.

## Before you start

Use Python 3.12 or newer and Groundworkers 0.15 through 0.19 (`>=0.15,<0.20`). The CLI uses the Groundworkers configuration API and can build the profile before the service starts. Compose expects a populated, checkpointed, vocabulary-only DuckDB host. The primary, vocabulary, and results roles must resolve to the same file and use `main`. The host needs an oa-configurator schema baseline.

Have the release directory and its `.delta.toml` descriptor ready. Use a separate DuckDB file for the layer database and a separate output directory for profile builds.

If you are working from a checkout, install the package into your Groundworkers environment with `uv pip install .`. For the host setup, see [Groundworkers initial local setup](https://australiancancerdatanetwork.github.io/groundworkers/from-scratch/).

## 1. Set up a build configuration

Keep your existing host connection and the `cdm_db` reference in the Groundworkers stack. Add a physical connection for the layer file, a logical database entry for it, and a profile recipe. Use an absolute database path. Paths such as `profiles_dir` resolve beside the stack configuration.

This example selects the layer whose descriptor has `[layer] id = "EXAMPLE"`. Save the build configuration as `build.toml`.

```toml
[connections.delta_layers]
dialect = "duckdb"
database_name = "/absolute/path/to/layers.duckdb"

[databases.delta_layers]
kind = "cdm"
connection = "delta_layers"

[tools.gw_delta_vocab]
layer_db = "delta_layers"
profiles_dir = "profiles"

[tools.gw_delta_vocab.profiles.default]
layers = ["EXAMPLE"]
```

Leave `serve_config` unset for the first build so you can decide where to use the result after looking at it.

If the host file has no baseline, confirm the primary, vocabulary, and results schema mappings first. Then select `build.toml` through `OA_CONFIG_PATH` and record the confirmed mapping:

```bash
omop-config acknowledge-schema-migration --database host --reason "Adopted the reviewed DuckDB vocabulary schema"
```

Replace `host` with the database name in the build configuration's `[tools.groundworkers].cdm_db` field. This records the expected schema placement for the host. The layer database holds its own records and can be created by the first install.

## 2. Validate and install the release

```bash
gw-delta-vocab validate release/ --descriptor release.delta.toml --config-path build.toml
gw-delta-vocab install release/ --descriptor release.delta.toml --config-path build.toml
gw-delta-vocab layers --config-path build.toml
```

Read error findings before installing. If a warning describes a deliberate choice, review the concept or relationship it names. The command can emit a complete JSON report with `--json`.

After install, check that `layers` lists the expected layer ID and version. This is the input available to the profile recipe.

## 3. Preview the selection, then build

```bash
gw-delta-vocab compose --dry-run --config-path build.toml
gw-delta-vocab compose --config-path build.toml
gw-delta-vocab profiles --json --config-path build.toml
```

The dry run checks the selected inputs and computes the planned profile. The build copies and verifies the profile files. If the build succeeds, open the vocabulary lock next to the DuckDB file and check its host identity and ordered layer versions. Those are the inputs you are about to serve.

## 4. Route a service to the verified build

To generate a serving configuration, add the following field to `[tools.gw_delta_vocab]` in `build.toml`. Choose a separate file beside `build.toml`.

```toml
serve_config = "serve.toml"
```

Run compose again, then start or restart Groundworkers using the generated file.

```bash
gw-delta-vocab compose --config-path build.toml
groundworkers --config-path serve.toml --describe
```

Use your deployment's normal Groundworkers launch command with `serve.toml`. In the restarted service, look up a known layer concept and check one relationship or ancestor that motivated the rollout. This checks what the service actually loaded. Keep using `build.toml` for layer and profile maintenance.
