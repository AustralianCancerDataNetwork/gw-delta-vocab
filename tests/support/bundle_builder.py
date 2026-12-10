"""Write small, synthetic OMOP delta releases for validation tests."""

from __future__ import annotations

import copy
import csv
import hashlib
import json
from pathlib import Path
from typing import Any

from support.host import SCORE

HEADERS = {
    "VOCABULARY_delta.csv": [
        "VOCABULARY_ID",
        "VOCABULARY_NAME",
        "VOCABULARY_REFERENCE",
        "VOCABULARY_VERSION",
        "VOCABULARY_CONCEPT_ID",
    ],
    "CONCEPT_CLASS_delta.csv": ["CONCEPT_CLASS_ID", "CONCEPT_CLASS_NAME", "CONCEPT_CLASS_CONCEPT_ID"],
    "CONCEPT_delta.csv": [
        "CONCEPT_ID",
        "CONCEPT_NAME",
        "DOMAIN_ID",
        "VOCABULARY_ID",
        "CONCEPT_CLASS_ID",
        "STANDARD_CONCEPT",
        "CONCEPT_CODE",
        "VALID_START_DATE",
        "VALID_END_DATE",
        "INVALID_REASON",
    ],
    "RELATIONSHIP_delta.csv": [
        "RELATIONSHIP_ID",
        "RELATIONSHIP_NAME",
        "IS_HIERARCHICAL",
        "DEFINES_ANCESTRY",
        "REVERSE_RELATIONSHIP_ID",
        "RELATIONSHIP_CONCEPT_ID",
    ],
    "CONCEPT_RELATIONSHIP_delta.csv": [
        "CONCEPT_ID_1",
        "CONCEPT_ID_2",
        "RELATIONSHIP_ID",
        "VALID_START_DATE",
        "VALID_END_DATE",
        "INVALID_REASON",
    ],
    "CONCEPT_ANCESTOR_delta.csv": [
        "ANCESTOR_CONCEPT_ID", "DESCENDANT_CONCEPT_ID",
        "MIN_LEVELS_OF_SEPARATION", "MAX_LEVELS_OF_SEPARATION",
    ],
    "DOMAIN_delta.csv": ["DOMAIN_ID", "DOMAIN_NAME", "DOMAIN_CONCEPT_ID"],
    "CONCEPT_SYNONYM_delta.csv": ["CONCEPT_ID", "CONCEPT_SYNONYM_NAME", "LANGUAGE_CONCEPT_ID"],
}

START, END = "2025-01-01", "2099-12-31"


def concept(
    concept_id: int,
    name: str,
    *,
    vocabulary: str = "TST",
    concept_class: str = "Survey",
    domain: str = "Observation",
    standard: str = "S",
    invalid: str = "",
) -> list[Any]:
    return [concept_id, name, domain, vocabulary, concept_class, standard, f"C{concept_id}", START, END, invalid]


def edge(first: int, second: int, relationship: str, invalid: str = "") -> list[Any]:
    return [first, second, relationship, START, END, invalid]


def base_tables() -> dict[str, list[list[Any]]]:
    return {
        "VOCABULARY_delta.csv": [["TST", "Test vocabulary", "", "TST 1.0", 2099000900]],
        "CONCEPT_CLASS_delta.csv": [],
        "CONCEPT_delta.csv": [
            concept(2099000001, "Test score one"),
            concept(2099000002, "Test score two"),
            concept(
                2099000900,
                "Test vocabulary",
                vocabulary="Vocabulary",
                concept_class="Vocabulary",
                domain="Metadata",
                standard="",
            ),
        ],
        "RELATIONSHIP_delta.csv": [],
        "CONCEPT_RELATIONSHIP_delta.csv": [
            edge(2099000001, 2099000001, "Maps to"),
            edge(2099000001, 2099000001, "Mapped from"),
            edge(2099000002, 2099000002, "Maps to"),
            edge(2099000002, 2099000002, "Mapped from"),
            edge(2099000001, SCORE, "Has property"),
            edge(SCORE, 2099000001, "Property of"),
            edge(2099000002, SCORE, "Has property"),
            edge(SCORE, 2099000002, "Property of"),
        ],
    }


BASE_DESCRIPTOR = """
[layer]
id = "TST"
version = "1.0"

[ids]
range = [2099000001, 2099000999]
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_bundle(
    directory: Path,
    tables: dict[str, list[list[Any]]] | None = None,
    *,
    manifest_patch: dict[str, dict[str, Any] | None] | None = None,
    manifest_fields: dict[str, Any] | None = None,
) -> Path:
    """Write the tables plus a manifest whose hashes and counts match them.

    ``manifest_patch`` overrides entry fields; a ``None`` value drops the file's entry.
    ``manifest_fields`` overrides top-level fields; a ``None`` value drops the field.
    """
    directory.mkdir(parents=True, exist_ok=True)
    tables = copy.deepcopy(base_tables() if tables is None else tables)
    files: dict[str, dict[str, Any]] = {}
    for name, rows in tables.items():
        path = directory / name
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(HEADERS[name])
            writer.writerows(rows)
        files[name] = {"rows": len(rows), "sha256": _sha256(path)}
    for name, patch in (manifest_patch or {}).items():
        if patch is None:
            del files[name]
        else:
            files[name] = files[name] | patch
    manifest: dict[str, Any] = {
        "vocabulary_id": "TST",
        "release": "1.0",
        "load_order": list(tables),
        "files": files,
    }
    for field, value in (manifest_fields or {}).items():
        if value is None:
            manifest.pop(field, None)
        else:
            manifest[field] = value
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return directory
