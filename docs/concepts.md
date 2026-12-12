# Understand vocabulary profiles

A profile gives you one OMOP vocabulary database in which to review a delta against the host release it will extend. A local source concept can map to a host standard, and a new standard concept can sit below a host ancestor. Both cases call for checking the combined vocabulary before using it for CDM mapping or serving it through Groundworkers.

## Choose the layers to build together

In the build configuration, a profile name identifies a selection of layer IDs. For example, this recipe selects the installed layer `EXAMPLE` against the host configured in the same stack.

```toml
[tools.gw_delta_vocab.profiles.review]
layers = ["EXAMPLE"]
```

Each layer ID has one active installed version. `gw-delta-vocab compose --profile review --config-path build.toml` resolves the IDs to those versions and builds a separate DuckDB file. Installing a newer edition changes the input to the next build. To compare two editions, keep the DuckDB files and locks from both builds.

Include any layer that supplies a concept referenced by another selected layer. An installed layer is available for selection, and the recipe determines whether its rows contribute to the profile. [Build your first profile](usage/first-profile.md)

When the build configuration names an embedding model and a DuckDB vector store, compose copies the store for the profile and embeds the standard concepts of every selected layer. `embed_layers` limits which layers receive generated vectors. When at least one layer is embedded, concepts supplied only by other selected layers are removed from the profile's copied store; concepts also supplied by an embedded layer or the host are retained. The lock counts skipped layer concepts as `missing_embeddings`. With `embed_layers = []`, no profile vector copy is made; the configured store is served unchanged, so any pre-existing vectors in it remain searchable.

```toml
[tools.gw_delta_vocab.profiles.review]
layers = ["EXAMPLE", "LARGE"]
embed_layers = ["EXAMPLE"]
```

With `embed_layers = []` the profile has no vector copy and serves the configured store unchanged, including any existing vectors for host concepts that a layer retires.

## Review the combined hierarchy

This example uses synthetic concept IDs. The host places concept `702` below `701`. The delta places its new standard concept `2099000001` below `702` using an `Is a` relationship and its inverse.

| Vocabulary | Child concept ID | Parent concept ID |
| --- | --- | --- |
| Host | `702` | `701` |
| Delta | `2099000001` | `702` |

The composed `CONCEPT_ANCESTOR` table gives `2099000001` the ancestor `701` at a minimum distance of two levels. Check the result in the built DuckDB file.

```sql
SELECT min_levels_of_separation
FROM concept_ancestor
WHERE ancestor_concept_id = 701
  AND descendant_concept_id = 2099000001;
```

A host upgrade can change that path even when the delta release is identical. For a grafted hierarchy, compare the ancestor rows in the two builds and check that the layer concepts still fall under the intended host ancestors. [Hierarchy and override policy](usage/authoring.md#choose-the-hierarchy-you-intend-people-to-query)

## Record the build you reviewed

The profile name identifies the recipe to run again. The build's `.vocab.lock.json` records the host version and file hash, the exact layer versions and checksums, and the profile hash. Use the lock to establish which inputs produced a set of mappings or ancestor rows. Use `gw-delta-vocab profiles --json --config-path build.toml` to find the built database by its profile hash.

Once a build is approved, the generated serving configuration points Groundworkers to that DuckDB file. [Check which build Groundworkers loaded](usage/operate.md#check-which-build-groundworkers-loaded)
