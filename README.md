# Groundworkers Delta Vocabulary Plugin

`gw-delta-vocab` validates OMOP delta releases and installs them as layers in a Groundworkers plugin database.

## Install

Register a separate DuckDB file in your Groundworkers stack. Create the parent directory first. The file can be absent before the first install.

```toml
[connections.delta_layers]
dialect = "duckdb"
database_name = "/path/to/gwdv.duckdb"

[databases.delta_layers]
kind = "cdm"
connection = "delta_layers"

[tools.gw_delta_vocab]
layer_db = "delta_layers"
```

```bash
gw-delta-vocab install "/path/to/release" \
  --descriptor "/path/to/layer.delta.toml" \
  --config-path "/path/to/stack.toml"
```

Installation validates the release before storing its OMOP rows, provenance, findings and derived ancestry. GBHI 2.1 installs as `GBHI@2.1` in `gwdv_l_gbhi_2_1`. Its declared composition paths go in `structure_closure`. To enable closure, choose one relationship from the inverse pair and declare its direction. Use `direction = "down"` when concept 1 is the whole and `direction = "up"` when concept 2 is the whole.

Reinstalling identical release and descriptor hashes leaves the database unchanged. Use a new layer version for changed content. The registry preserves the validation findings of installed versions and records refusals for versions awaiting installation when the store is writable. The host CDM, vocabulary and vector store are read-only during setup. The layer file must be separate, contain only tables in `gwdv_*` schemas and have a filename stem distinct from its schema names.

## Validate

Pass the release folder and its descriptor TOML file.

```bash
gw-delta-vocab validate "/path/to/release" \
  --descriptor "/path/to/layer.delta.toml" \
  --config-path "/path/to/stack.toml"
```

Omit `--config-path` to use the active Groundworkers stack. Validation reads the host vocabulary, release files and any configured installed layers. It checks ancestry and structure closure before installation.

Include the OMOP CDM 5.4 vocabulary tables that the layer supplies. Use table names such as `CONCEPT.csv` or `CONCEPT_delta.csv`. Headers and filenames are case-insensitive. Use comma- or tab-separated table rows. Athena version-to-version patches with operation columns require Athena's update process.

The descriptor supplies the layer ID and version. If you include a `manifest.json`, list each input file with its SHA-256 checksum and row count. A supplied manifest must include `vocabulary_id`, `release` and `load_order`. The vocabulary ID and version must agree with the descriptor. Optional `concept_metadata.csv` and `relationship_metadata.csv` files carry row provenance.

Each finding has a code and an explanation. Use `--json` to consume the report in a script.

| Exit code | Meaning |
| --- | --- |
| `0` | Validation passed. Review any warnings. |
| `1` | Validation found errors in the release. |
| `2` | The command could not run with the supplied arguments or inputs. |

### Validate offline

Use `--write-snapshot FILE` during a host-backed validation to capture the vocabulary facts read for that release. Choose a new output file. Use `--offline FILE` to validate the same release against that snapshot without connecting to the host.

## Layers

```bash
gw-delta-vocab layers --config-path "/path/to/stack.toml"
```

The listing includes each installed layer's version, the host vocabulary version used for validation, and the ancestry row count and SHA-256 hash. The hash covers the four integer ancestry columns in ancestor and descendant order, comma-separated, with one newline per row.

Groundworkers' headless plugin readiness check reports database reachability and installed layer IDs. Omitting `layer_db` produces a readiness warning. The registry schema defaults to `gwdv_state`. A custom name must match `gwdv_[a-z0-9_]+`.

## Compose

Set `profiles_dir` in `[tools.gw_delta_vocab]`. Relative paths resolve against the stack configuration. Use a directory separate from the host and the layer database. The host must be a checkpointed DuckDB containing only vocabulary, relationship classification, and the drift registry. All CDM roles use `main`.

```toml
[tools.gw_delta_vocab]
layer_db = "delta_layers"
profiles_dir = "profiles"
serve_config = "serve.toml"   # optional: the config groundworkers serves from
```

```bash
gw-delta-vocab compose --config-path "/path/to/stack.toml"
gw-delta-vocab profiles --config-path "/path/to/stack.toml"
```

Compose copies the host and appends all installed layers at their default role. It skips identical rows and refuses differing rows with the same key. It runs strict relationship classification and acknowledges the drift baseline on the copy. A successful build publishes `gwdv_p_default__<hash16>.duckdb` and `gwdv_p_default__<hash16>.vocab.lock.json`. Repeat builds reuse matching files and state. Groundworkers setup also offers **Compose vocabulary profile**.

### Swap

With `serve_config` set, compose ends by writing that file: a copy of the stack config whose CDM entry points at the built profile through a `gwdv_profile_default` connection. The file must sit beside the stack config, so relative paths resolve the same, and must not be the stack config itself. Compose verifies the candidate in a fresh process (profile metadata, layer concepts and classification) before it replaces the file, and keeps the previous one at `<serve_config>.bak`. An unchanged route leaves the file alone. Restart the server that reads `serve_config` to pick up a swap.

Keep composing, validating and installing from the stack config, which still points at the host. Compose refuses a config whose CDM entry already points into `profiles_dir`. The swap leaves the vector store on the host's store, so layer concepts have no embeddings until profile vectors exist.

### Contracts

- **Vocabulary lock 1.0.** The [JSON Schema](src/gw_delta_vocab/resources/contracts/vocab.lock.schema.json) and [examples](src/gw_delta_vocab/resources/contracts/fixtures/) describe the host, layer identities, input checksums and classification checksum. The profile hash also includes table modes, the omop-graph version and contract versions. JSON keys are sorted, and the lock contains no timestamps or paths. Compose produces locks without a hold.
- **Layer provenance 1.0.** The [table definitions](src/gw_delta_vocab/composition/provenance.py) live in `main`. `concept_layer` has one row per layer concept. `role` is the layer's profile role, `target_scope` is `standard`, `trust` is NULL, and `caveat_ids` lists layer caveats by their one-based descriptor position as `<id>@<version>:caveat:<position>`. `concept_override` records an override's layer, type, affected table, JSON key and before/after values, and status. It is empty in M4. `gwdv_profile` records the profile hash, lock SHA-256 and both contract versions.
- **Build registry.** `profiles_dir/profile_builds.duckdb` owns `gwdv_state.profile_build` by default. The registry records verified builds. Compose keeps `layer_db` read-only.

## Known limits

GBHI 2.1 is the verified installation and composition target. Composition supports DuckDB, one `default` profile and the `standard` role. Vocabulary tables are materialised in place, and compose keeps previous builds. The swap rewrites `serve_config` but does not restart servers, and does not wait for profile vectors (03 TR-16). Applying overrides, rebuilding ancestry for overrides, embeddings and plugin MCP tools are not implemented. Releases cannot ship `source_to_concept_map` yet (`A-TABLE-UNSUPPORTED`): omop-alchemy 3.0.x adds non-CDM columns to that table, including a required `start_date`. Express source codes as non-standard concepts with `Maps to` relationships. Compose carries the host's own `source_to_concept_map` through unchanged.

## Development

```bash
uv sync --extra dev
uv run ruff check .
uv run ty check src/
uv run pytest -q
uv build
```
