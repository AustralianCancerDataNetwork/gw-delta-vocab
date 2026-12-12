# Findings

Use the code to identify the rule, then use the table and key to find the input row. During compose, an ancestry finding can name an edge across the host and a layer. Compare it with the vocabulary lock and the selected release rows.

Warnings describe a reviewable condition, such as overlap or a dropped hierarchy edge. Errors prevent the operation. Some warnings become informational when the descriptor declares the intended behavior.

<!-- finding-table -->

| Code | Default severity | Meaning | How to fix |
| --- | --- | --- | --- |
| `ANCESTRY_CYCLE` | error | The combined hierarchy contains a cycle. | Correct one of the links in the reported chain. |
| `ANCESTRY_EDGE_DROPPED` | warning | A hierarchy edge is not used; its reason names the endpoint and cause. | Fix the endpoint, or use the suggested Maps to target as the parent. |
| `ANCESTRY_EDGE_REMAPPED` | info | A hierarchy edge uses the parent's standard mapping target. | Review the parent and replacement if the graft is unexpected. |
| `ANCESTRY_EXCLUDE_UNKNOWN` | error | The excluded relationship ID is unknown. | Use a relationship ID from the release or host. |
| `ANCESTRY_LEVELS_INVALID` | error | Shipped ancestry levels are inconsistent. | Correct the levels and use zero only for self rows. |
| `ANCESTRY_RELATIONSHIP_INVALID` | error | The relationship cannot be used as declared for ancestry. | Use the ancestry-defining relationship or identify its reverse. |
| `ANCESTRY_SHIPPED_MISMATCH` | warning | Shipped levels disagree with derived ancestry. | Update the hierarchy relationships or the shipped closure. |
| `ATTRIBUTE_TARGET_STANDARD` | warning | The release uses a standard concept where the host uses non-standard attributes. | Review the target flag and relationship semantics. |
| `CHECKSUM_MISMATCH` | error | A file checksum differs from the manifest. | Use the published file or regenerate the manifest. |
| `CLASSIFICATION_HAS_MAPS_TO` | error | A classification concept has an outgoing Maps to row. | Remove the row or correct the classification flag. |
| `COLUMN_DUPLICATE` | error | A header repeats a column. | Keep one column with that name. |
| `COLUMN_MISSING` | error | An OMOP column is absent. | Add the required column to the export. |
| `COLUMN_UNEXPECTED` | warning | The OMOP layout has an additional column. | Use the OMOP schema or move the field to a provenance file. |
| `CUSTOM_CONCEPT_HOST_VOCABULARY` | warning | A custom concept uses a vocabulary the layer does not define. | Assign the concept to a vocabulary owned by the release. |
| `DEPRECATED_CONCEPT_FLAGGED` | error | A deleted concept carries a standardness flag. | Clear the flag or correct the invalid reason. |
| `DUPLICATE_CONCEPT_CODE` | error | Valid concepts share the same vocabulary and code. | Assign unique codes within the vocabulary. |
| `DUPLICATE_HOST_NAME` | warning | A concept duplicates a host name and domain. | Check the overlap and declare its scope when intended. |
| `DUPLICATE_KEY` | error | A table key appears more than once. | Keep one row per key. |
| `EMBEDDINGS_SKIPPED` | info | The profile recipe does not generate vectors for some selected layer concepts. | Add the layers to `embed_layers` if the profile should generate vectors for them. |
| `FILE_AMBIGUOUS` | error | Multiple files could supply the same table. | Keep one file for each table. |
| `FILE_MISSING` | error | A required or listed file is absent. | Restore the file or correct the manifest. |
| `FILE_UNLISTED` | error | An intake file is absent from the manifest. | List the file with its checksum and count. |
| `HOST_CONCEPT_SUPERSEDED` | info | An in-scope crosswalk selects a host retirement. | Review the crosswalk if the retirement is unexpected. |
| `HOST_VOCABULARY_VERSION` | info | The validation host version was recorded or has changed. | Review and recompose after a host update. |
| `ID_BELOW_CUSTOM_FLOOR` | error | A new concept ID is below the custom range. | Allocate a custom concept ID. |
| `ID_OUTSIDE_RANGE` | error | A new concept ID falls outside the declared block. | Correct the ID or the block in the descriptor. |
| `ID_RANGE_OVERLAPS_LAYER` | error | Two active layer ranges overlap. | Change the allocation or remove the other layer. |
| `ID_RANGE_RESERVED` | warning | The range overlaps a reserved block or names an unknown block. | Confirm the allocation or declare an authorized takeover. |
| `LAYER_CONTENT_CONFLICT` | error | An installed version already has different contents. | Publish the changed release under a new version. |
| `LAYER_SCHEMA_CONFLICT` | error | A database schema already occupies the installation name. | Inspect the layer database and its registry. |
| `LOAD_ORDER_INVALID` | error | The manifest load order is invalid. | List the declared tables in load order. |
| `MANIFEST_INVALID` | error | The manifest cannot supply the expected metadata. | Correct the manifest format. |
| `MAPS_TO_SELF_DERIVED` | info | Compose added omitted standard self mappings. | Review the count against the standards in the release. |
| `MAPS_TO_TARGET_NOT_STANDARD` | error | A mapping targets an invalid or non-standard concept. | Map to an active standard concept. |
| `METADATA_CONCEPT_OWNED` | info | A namespace row references the layer's own metadata concept. | Check that the namespace is intentionally layer-owned. |
| `METADATA_CONCEPT_SHAPE` | error | A namespace points to a concept with incorrect metadata flags or type. | Use the matching metadata vocabulary, class and domain. |
| `NAMESPACE_TAKEN` | error | A namespace ID is already owned. | Choose an unused ID or reference the existing namespace. |
| `NAMESPACE_UNKNOWN` | error | A concept names a namespace that does not exist. | Supply the namespace or correct its ID. |
| `ORPHAN_STANDARD_CONCEPT` | warning | A standard concept violates the declared hierarchy mode. | Add the intended connections or select the appropriate mode. |
| `OVERRIDE_DECLARED` | info | The descriptor permits the override. | Review the selected scope if the override is unexpected. |
| `OVERRIDE_NOT_ALLOWED` | error | An override falls outside the declared grant. | Remove the row or explicitly allow its supported type and scope. |
| `OVERRIDE_UNSUPPORTED` | error | The override type is unsupported. | Remove the host change or use a supported operation. |
| `OVERRIDE_UNUSED` | warning | No release rows match this override grant. | Remove the unused grant or correct its scope. |
| `PATCH_FORMAT_UNSUPPORTED` | error | The file contains Athena patch operations. | Supply ordinary OMOP table rows. |
| `PROFILE_HAS_NO_LAYERS` | warning | The composed profile selects no layers although layers are installed. | List the layers in the profile, or keep it for a deliberate host-only build. |
| `PROFILE_KEY_CONFLICT` | error | A profile key has conflicting values. | Resolve the conflicting source rows. |
| `REFERENCES_CHECKED` | info | Validation checked external concept references. | Inspect reference findings if IDs are missing. |
| `REFERENCE_INVALID` | warning | A referenced host concept is no longer valid. | Use an active replacement where appropriate. |
| `REFERENCE_MISSING` | error | A referenced concept or namespace is absent. | Fix the reference or include its owning layer. |
| `REFUSAL_UNRECORDED` | warning | An install refusal could not be recorded. | Inspect layer database availability before retrying. |
| `RELATIONSHIP_CLASSIFICATION_INVALID` | error | A relationship classification fails omop-graph validation. | Correct the class, direction or generalisation declaration. |
| `RELATIONSHIP_INVERSE_MISSING` | error | A relationship has no matching active inverse. | Supply the inverse using the relationship vocabulary. |
| `RELATIONSHIP_UNKNOWN` | error | A relationship or its reverse is undefined. | Supply its relationship metadata or use an existing ID. |
| `RELATIONSHIP_USAGE_DIVERGES` | warning | Class pairs diverge from observed host use. | Declare intentional semantics or correct the pair. |
| `RELEASE_ID_MISMATCH` | error | The manifest, vocabulary rows and descriptor disagree. | Align the layer release identity and vocabulary version. |
| `REPLACED_CONCEPT_FLAG_INVALID` | warning | A replaced concept is not marked as updated. | Set its invalid reason to U. |
| `REPLACED_CONCEPT_NOT_MAPPED` | warning | A replaced concept lacks a mapping to its successor. | Add the Maps to and inverse rows. |
| `ROW_COUNT_MISMATCH` | error | The file row count differs from the manifest. | Correct the file or regenerate the manifest. |
| `ROW_UNPARSEABLE` | error | A row cannot be parsed using the OMOP field types. | Correct the reported source row. |
| `STANDARD_MAPS_ELSEWHERE` | error | A valid layer standard maps to a different concept. | Correct the flag or map the concept to itself. |
| `STRUCTURE_CYCLE` | error | A declared structure contains a cycle. | Correct a link in the reported chain. |
| `STRUCTURE_RELATIONSHIP_INVALID` | error | A structure relationship or its declaration is inconsistent. | Select one direction of a known inverse pair. |
| `SUPERSESSION_CROSSWALK_AMBIGUOUS` | error | A host concept has competing layer replacements. | Select one standard replacement. |
| `SUPERSESSION_OUT_OF_SCOPE` | error | A crosswalk would retire a host concept outside its permitted scope. | Correct the crosswalk or declare its intended scope. |
| `TABLE_UNSUPPORTED` | error | Intake cannot use this table with the installed OMOP schema. | Express mappings with OMOP concept relationships for now. |

<!-- end-finding-table -->
