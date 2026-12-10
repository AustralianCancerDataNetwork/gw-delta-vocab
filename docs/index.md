# OMOP delta vocabularies

## Why use a delta vocabulary?

A **delta vocabulary** is a versioned set of explicitly allowed changes to an existing OMOP vocabulary. It can make local codes available for mapping and add concepts that the host vocabulary does not yet represent.

Use the `gw-delta-vocab` CLI to validate and install releases and build a vocabulary profile. The CLI uses Groundworkers libraries and stack configuration. These steps can run before starting the Groundworkers service.

The input is a directory of OMOP table exports. Put new concept IDs, source codes, and standard status in `CONCEPT_delta.csv`. Put mappings and hierarchy edges in `CONCEPT_RELATIONSHIP_delta.csv`, where both endpoints are OMOP concept IDs. Add the vocabulary and other namespace tables for identifiers the release introduces, and `CONCEPT_SYNONYM_delta.csv` if it supplies synonyms. The loader accepts comma-separated CSV and Athena-style tab-delimited files with OMOP column headers. Supply one file per table and pass the layer's `.delta.toml` descriptor separately.

## Build the release in CVB

The delta vocabulary release is built in OHDSI Custom Vocabulary Builder (CVB). This builds OMOP table rows from SSSOM-style mapping sheets against a core vocabulary such as an Athena release. 

Configure the project and its concept ID allocation, review the build's changes to concepts and relationships, then use the reviewed exports from the package's `Ontology/` directory. 

* [Custom Vocabulary Builder](https://github.com/OHDSI/CustomVocabularyBuilder#customvocabularybuilder) 
* [CVB release layout](https://github.com/OHDSI/CustomVocabularyBuilder/wiki/Release-Packages-and-Provenance)
* [Prepare a CVB release for loading](usage/authoring.md#prepare-a-cvb-release-for-loading)

| Stage | Effect |
| --- | --- |
| `validate` | Checks the release against the build host and installed layers. Review concept ID and namespace collisions, missing concept references, missing inverse relationships, and invalid mapping targets. |
| `install` | Saves the supplied vocabulary rows, descriptor, and findings in the layer database. Installing a new release under the same layer ID makes it the active edition for future builds. |
| `compose` | Copies the host vocabulary and adds the selected layers' concept and relationship rows. For eligible rows, identical keys and values are kept once. Conflicting values under the same key block the build. |

## Relationship handling

* Provide both directions of authored relationships according to `RELATIONSHIP.reverse_relationship_id`. For example, a source-to-standard `Maps to` row pairs with `Mapped from` in the reverse direction. 
* Compose derives missing self mappings for eligible layer standards and recomputes `CONCEPT_ANCESTOR` over the selected host and layer graph. 
* Host-facing changes such as adding a relationship between two host concepts require the corresponding descriptor permission. [Describe relationship and hierarchy policy](usage/authoring.md#choose-the-hierarchy-you-intend-people-to-query)

## Why serve the delta with Groundworkers?

A new source concept from a delta can map to a standard concept in the host. The combined profile lets Groundworkers find the source code, follow the mapping, and query the standard concept's ancestors through the same vocabulary. [Groundworkers vocabulary and mapping capabilities](https://australiancancerdatanetwork.github.io/groundworkers/concepts/)

The package also provides a Groundworkers plugin for setup and readiness checks. At runtime, Groundworkers queries the composed DuckDB file through its existing vocabulary tools.

The profile is a vocabulary-only DuckDB database. Clinical data loading stays with the CDM ETL, which can use the approved concept IDs and mappings when populating fields such as `observation_concept_id`. [OMOP CDM vocabulary mapping](https://ohdsi.github.io/CommonDataModel/vocabulary)

- [Build and inspect a profile](usage/first-profile.md).
- [Understand what a profile build contains](concepts.md).
- [Check which build Groundworkers loaded](usage/operate.md#check-which-build-groundworkers-loaded).
