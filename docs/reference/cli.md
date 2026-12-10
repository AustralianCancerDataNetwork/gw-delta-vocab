# Commands

Use `--config-path build.toml` to select the Groundworkers stack for an operation. When you omit it, the active oa-configurator path applies.

| Command | Use it to |
| --- | --- |
| `validate RELEASE --descriptor FILE` | Inspect input findings against the routed host and the active layer registry. |
| `install RELEASE --descriptor FILE` | Validate and store one active edition of a layer. Installing identical inputs again reuses the stored edition. |
| `layers` | List the active layer versions available to profile recipes. |
| `uninstall LAYER_ID` | Remove an active layer from the layer database. |
| `compose --profile NAME` | Assemble and verify a named profile. The default name is `default`. |
| `compose --dry-run` | Inspect the computed plan without writing profile files or a serve configuration. |
| `compose --rebuild` | Recover a known build when some of its files are missing, or replace build files that have no record. |
| `profiles` | List registered builds, their paths, and which build is configured to be served. |
| `profiles --prune --keep N` | Retain the served build and the newest `N` other completed builds, and remove build files with no record. The default for `N` is 2. |

The human report shows totals by code and severity, plus a bounded set of examples. Use `--show info` to include informational examples and `--max-per-code N` to change the cap. For a complete list from validate, install, or compose, use `--json`. The `layers` and `profiles` lists also support JSON output.

| Exit status | Meaning |
| --- | --- |
| `0` | The operation succeeded. Review any warnings in the report. |
| `1` | Data or profile findings prevented the operation. |
| `2` | The arguments or configuration are invalid, or a required path is missing. |
| `3` | An operation failed. Use the error details or incident ID to investigate. |
