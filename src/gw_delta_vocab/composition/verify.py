"""Verify a profile through the public host setup API in a new process."""

import csv
import json
import sys
from pathlib import Path

from sqlalchemy import text

from gw_delta_vocab.adapters.host import open_host_config
from gw_delta_vocab.adapters.layer_db import duckdb_file
from gw_delta_vocab.adapters.omop_delta import sha256_file
from gw_delta_vocab.composition.plan import PROVENANCE_VERSION


def check_profile(file: Path, lock_path: Path, mapping_path: Path) -> None:
    lock = json.loads(lock_path.read_bytes())
    with mapping_path.open(encoding="utf-8", newline="") as stream:
        mappings = tuple(csv.DictReader(stream))
    with open_host_config(None) as app, app.cdm_session_factory() as session:
        if duckdb_file(app.cdm_database.connection.url) != file.resolve():
            raise ValueError("The derived config did not route to the profile file.")
        metadata = session.execute(text(
            "SELECT profile, profile_hash, lock_sha256, lock_contract_version, "
            "provenance_contract_version FROM main.gwdv_profile"
        )).one()
        if tuple(metadata) != (
            lock["profile"], lock["profile_hash"], sha256_file(lock_path),
            lock["contract_version"], PROVENANCE_VERSION,
        ):
            raise ValueError("The profile metadata does not match the vocabulary lock.")

        missing = session.execute(text(
            "SELECT concept_id FROM main.concept_layer l "
            "WHERE NOT EXISTS (SELECT 1 FROM main.concept c WHERE c.concept_id = l.concept_id) LIMIT 1"
        )).scalar()
        if missing is not None:
            raise ValueError(f"Layer concept {missing} is missing from the routed concept table.")

        actual = set(session.execute(text(
            "SELECT relationship_id, predicate_kind, predicate_subkind, direction "
            "FROM main.relationship_mapping"
        )).tuples())
        expected = {
            (row["r_id"], row["class"], row["subclass"], row["direction"] or None)
            for row in mappings
        }
        if missing_mappings := expected - actual:
            raise ValueError(f"The profile is missing classifications: {sorted(missing_mappings)[:5]}.")


if __name__ == "__main__":
    check_profile(*(Path(path) for path in sys.argv[1:]))
