# Operate a profile

Before making a change, record the currently served profile hash. The lock for that build answers which vocabulary the service used. Keeping that reference helps you trace a change to the layer release, host vocabulary, or serving route.

```bash
gw-delta-vocab profiles --json --config-path build.toml
```

## Make the change at the right point

| You want to… | Make the change here |
| --- | --- |
| Test another edition of a layer | Validate and install the new version. Compose each profile that should pick it up. |
| Update the host vocabulary | Point the build configuration to the prepared host. Compose and review ancestry and reference findings under that host. |
| Exclude a layer from one profile | Remove its ID from that recipe, then compose it. |
| Remove a layer from use | Remove its ID from every recipe that should stop including it. Uninstall it when no future build needs it. |
| Return a service to a known build | Restore a saved serving configuration for an intact profile, then restart. Keep the profile database, lock, and any matching vector store together. |
| Recover a build with a missing file, or build files with no registry record | Run `compose --rebuild` from the same inputs. Confirm the expected hash and verify the serving route. |
| Move or copy a stack | Move the profiles folder with it and update the paths in the build configuration. Records keep file names only, so compose reuses the builds in the new location and rewrites the serve file. |

When compose changes the generated serve file, it saves the preceding file as `serve.toml.bak` for a serve file named `serve.toml`. Keep any additional serving configurations you need for rollback in a separate location and retain the profile files they reference.

Restart after changing the serve route. Check a layer concept and a representative ancestor or crosswalk in the restarted service. After you have verified the new route and the rollback builds you need, prune old builds if appropriate.

```bash
gw-delta-vocab profiles --prune --keep 2 --config-path build.toml
```

Pruning retains the configured served build and the requested number of other recent completed builds. It also removes build files that have no registry record. Check older builds separately if another process or saved configuration still uses them.

## Check which build Groundworkers loaded

When a new layer version is installed and queries still return the old vocabulary, trace the version through the build and deployment.

1. Run `gw-delta-vocab layers --config-path build.toml`. Confirm the new version is active and its layer ID appears in the intended profile recipe.
2. Run `gw-delta-vocab profiles --json --config-path build.toml`. Find the build for that recipe and check its `layers` and `valid_lock` fields. Compose the profile if there is no verified build with the intended inputs. When `serve_config` is configured, `served: true` identifies the build that file points to.
3. Check that Groundworkers was started with the serving configuration for the intended build. Restart the process after updating that file. Verify the result with a concept, mapping, or ancestor that changed in the release.

## Diagnose build and query issues

| Symptom | What to check |
| --- | --- |
| Install succeeded and compose reports a missing reference | Look at the source table and column in the finding. Check that the selected profile includes the layer that owns the target, or that the intended host provides it. |
| A previously working layer now causes a cycle | Read the reported concept IDs as a joined path. Check host ancestry changes and each selected layer's ancestry overrides. |
| A concept appears in lookup and is absent from embedding search | Check the reported vector coverage and the profile's `embed_layers`. Compose can populate a profile-owned copy of a separate DuckDB vector store when its configured provider and registered embedding model are available. |
| The profile list shows missing or invalid files | Compare the build path, lock, and serving configuration. Use `--rebuild` for a matching build with missing files or no record. Investigate a mismatched lock before switching the service. |
| Compose refuses to replace the serve file | Use an unused file beside the build configuration. Keep service-specific settings in the build configuration so they can flow into a verified generated copy. |

Findings identify concepts and source columns. When a fix could change the meaning of a standard mapping, take the specific row and its finding to the steward.
