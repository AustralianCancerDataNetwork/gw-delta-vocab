# Describe a release

Treat the release folder as evidence of what the steward shipped. Use the descriptor to state the policy for interpreting those rows alongside the host. Keeping them together lets someone distinguish an intended host-facing change from an accidental collision.

## Build the OMOP tables in CVB

Configure the CVB project with its mapping sheets, concept ID block, and build settings. Record the Athena or other core vocabulary release used for the build so the host for validation can be matched to it. For a mapping sheet project, CVB's local workflow includes these review commands:

```bash
bin/cvb check-sheet example --db
bin/cvb build example --dry-run
```

Replace `example` with the configured CVB project ID. Review additions, mapping target changes, standard status changes, removed relationships, and any blocking findings before accepting an export. CVB can export an applied project with `bin/cvb export example`. An approved CVB package also carries its generated tables under `Ontology/`. [CVB setup and commands](https://github.com/OHDSI/CustomVocabularyBuilder#usage) · [CVB release layout and review](https://github.com/OHDSI/CustomVocabularyBuilder/wiki/Release-Packages-and-Provenance)

## Prepare a CVB release for loading

1. **Select the OMOP table exports.** Use one file per table, such as `concept_delta.csv` or `CONCEPT.csv`. Keep the OMOP column names. Include the namespace rows and their metadata concepts for new vocabulary IDs, domains, concept classes, or relationship types. Export concept relationships with their reverse rows and include any synonyms the profile should serve.
2. **Separate the ETL and audit artifacts.** Keep CVB's `Mappings/`, `Provenance/`, and original manifest with the build record. A `source_to_concept_map.csv` in the load folder triggers `TABLE_UNSUPPORTED` in gw-delta-vocab. Keep that export with the ETL inputs. For row-level provenance during install, supply the supported `concept_metadata.csv` and `relationship_metadata.csv` formats.
3. **Describe the load folder.** Supply the layer ID, version, concept ID allocation, and host-facing policy in the descriptor. If you include a loader `manifest.json`, populate `files` with each input filename, its `sha256`, and its data-row count in `rows`. When declaring a release identity, include `vocabulary_id`, `release`, and `load_order`. Use the actual filenames in that load folder. The CVB package manifest has its own format and checksums.
4. **Validate against the target host.** Resolve missing concept endpoints and metadata references before install. If a relationship points into another layer, include that layer in the eventual profile recipe as well.

For example, with the exports staged in `release/`:

```bash
gw-delta-vocab validate release/ --descriptor release.delta.toml --config-path build.toml --json
```

## Identify what you own

Give the layer a stable ID. Use a new version when its contents change. A profile selects the ID, and each build records the version it used. Declare the inclusive concept ID allocation so validation can check new IDs and detect conflicts with another installed layer.

```toml
[layer]
id = "EXAMPLE"
version = "1.0"
steward = "Example vocabulary maintainers"

[ids]
range = [2099100001, 2099100999]
```

Use the OMOP namespace tables in the release to define its vocabulary, domain, concept class, and relationship identifiers. For a custom predicate, classify it under `[relationship_classes]` using the omop-graph kind and subkind. For a custom hierarchy predicate, give both directions the appropriate classifications. Describe a component chain under `[relationship_semantics]` when its whole-to-part direction is important to validation.

A manifest can carry the release identity and list the files, expected row counts, checksums, and load order. Regenerate that information when you change the release. With a manifest, validate can tell a missing listed file from a table that the release never supplied.

## Choose the hierarchy you intend people to query

| Intent | Policy |
| --- | --- |
| The concepts are independent of a hierarchy | Use `modes = ["flat"]`. |
| The layer supplies a hierarchy that can stand on its own | Use `["tree"]` so isolated standard concepts warrant review. |
| Standard layer concepts should connect to the host hierarchy | Use `["grafted"]` and review standards that reach no host ancestor. |
| Some layer hierarchy edges point at a non-standard parent with a valid standard equivalent | Add `"via_maps_to"` to your chosen mode. A parent is remapped when it has a unique valid standard target. Review dropped-edge findings when that choice cannot be made. |

This excerpt from `CONCEPT_RELATIONSHIP_delta.csv` pairs a child-to-parent `Is a` row with the parent-to-child `Subsumes` row. Validation checks that an active relationship has an active inverse in the release.

```csv
CONCEPT_ID_1,CONCEPT_ID_2,RELATIONSHIP_ID,VALID_START_DATE,VALID_END_DATE,INVALID_REASON
2099100002,2099100001,Is a,2025-01-01,2099-12-31,
2099100001,2099100002,Subsumes,2025-01-01,2099-12-31,
```

The profile computes ancestor paths across the host and all selected layers. A supplied `CONCEPT_ANCESTOR` file is checked against the derived levels and never replaces them. Under an allowed ancestry override, a one-level row with a foreign descendant declares a direct parent; deeper rows are only compared, and a row that no path supports is reported and not used.

When an edge is dropped, its finding names the edge and a reason: `CHILD_` or `PARENT_` followed by `MISSING`, `INVALID` or `NOT_STANDARD`; `PARENT_MAPS_TO_UNRESOLVED` or `PARENT_MAPS_TO_CHILD` under `via_maps_to`; or `SUPERSEDED_ENDPOINT`. A non-standard parent with a unique standard `Maps to` target names that target. A non-standard child is reported as info, because OMOP ancestry never includes non-standard concepts. When an edge is dropped or reported in a cycle, inspect its original concept IDs and relationship direction. Review whether the predicate expresses ancestry or a structural relationship such as `Has component` before changing an edge that affects descendant queries.

## Review every change to the host surface

An override declaration grants permission for specific rows. The release still needs to supply those rows. Use a vocabulary scope when an addition should apply only to a particular external vocabulary.

```toml
[overrides]
allow = ["synonym_foreign"]

[overrides.vocabularies]
synonym_foreign = ["HOST"]
```

Supported override types cover ancestry, additive relationships between foreign concepts, and foreign synonyms. For host standard replacement, use `[supersedes]` with explicit host concept IDs or vocabulary and class filters. An active host-to-layer `Maps to` crosswalk inside that scope is the decision to retire the host standard in the built profile. A scope can record expected overlap even when the release contains no retirement crosswalk.

Review the first matching cases with the person who owns the vocabulary, then use the full JSON report to check the scope at scale. Use [the findings reference](../reference/findings.md) to interpret details such as duplicate names, out-of-scope crosswalks, and mismatched shipped ancestry.
