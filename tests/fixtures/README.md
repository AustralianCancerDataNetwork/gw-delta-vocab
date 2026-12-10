# Synthetic vocabulary fixtures

`example-release/` is an original OMOP delta for a fictional observation vocabulary. It includes a short hierarchy, a separate component chain, two custom relationship types, a withdrawn concept, and two provenance rows. The manifest fingerprints the CSVs, and `example.delta.toml` supplies the layer policy.

The tests build their own DuckDB host using the seed in `tests/support/host.py`. All concept IDs, names, and hierarchy rows in the seed are invented for testing. Only the table layout and standard OMOP relationship identifiers follow OMOP conventions.
