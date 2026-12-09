"""Read OMOP vocabulary table files and optional release metadata."""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from itertools import chain
from math import isfinite
from pathlib import Path
from typing import Any, Literal, TextIO

from omop_alchemy.cdm.model.flags import (
    BooleanFlag,
    InvalidReasonFlag,
    StandardConceptFlag,
)
from omop_alchemy.cdm.model.vocabulary import (
    Concept,
    Concept_Ancestor,
    Concept_Class,
    Concept_Relationship,
    Concept_Synonym,
    Domain,
    Drug_Strength,
    Relationship,
    Vocabulary,
)
from omop_alchemy.cdm.specification import FIELD_LEVEL_CSV

from gw_delta_vocab.adapters.base import LayoutNotRecognised
from gw_delta_vocab.model import (
    DeltaBundle,
    Finding,
    ProvenanceRow,
    Severity,
    SourceInfo,
)

MANIFEST = "manifest.json"
MAX_PARSE_FINDINGS_PER_FILE = 20

Parser = Callable[[str], Any]


def _text(value: str) -> str:
    if value == "":
        raise ValueError("value is required")
    return value


def _optional_text(value: str) -> str | None:
    return value or None


def _integer(value: str) -> int:
    number = int(value)
    if not -(2**31) <= number < 2**31:
        raise ValueError("expected a signed 32-bit integer")
    return number


def _float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("expected a finite number")
    return number


def _optional_float(value: str) -> float | None:
    return _float(value) if value else None


@dataclass(frozen=True)
class _Column:
    name: str
    parse: Parser


def _cols(*pairs: tuple[str, Parser]) -> tuple[_Column, ...]:
    return tuple(_Column(name, parse) for name, parse in pairs)


_MODELS = {
    model.__tablename__: model
    for model in (
        Vocabulary, Concept_Class, Domain, Concept, Relationship,
        Concept_Relationship, Concept_Ancestor, Concept_Synonym, Drug_Strength,
    )
}
# Tables a release may not ship yet. source_to_concept_map: omop-alchemy 3.0.x adds non-CDM
# columns to it (start_date NOT NULL via DatedEvent), so its rows cannot be stored or composed.
# Drop this entry once omop-alchemy ships its schema fix.
_UNSUPPORTED_TABLES = {
    "source_to_concept_map": (
        "source_to_concept_map is not supported yet (omop-alchemy 3.0.x schema). "
        "Express source codes as non-standard concepts with 'Maps to' relationships."
    ),
}
_TABLE_FILES = {f"{table}{suffix}.csv" for table in _MODELS for suffix in ("", "_delta")}
_FLAG_TYPES = {
    "standard_concept": StandardConceptFlag,
    "invalid_reason": InvalidReasonFlag,
    "is_hierarchical": BooleanFlag,
    "defines_ancestry": BooleanFlag,
}
_SCALAR_PARSERS: dict[str, Parser] = {
    "integer": _integer,
    "float": _float,
    "date": date.fromisoformat,
}


def _cdm_column(field: dict[str, str]) -> _Column:
    name = field["cdmFieldName"].lower()
    datatype = field["cdmDatatype"].lower()
    required = field["isRequired"].lower() in {"yes", "true"}
    flag_type = _FLAG_TYPES.get(name)
    max_length = (
        int(datatype.removeprefix("varchar(").removesuffix(")"))
        if datatype.startswith("varchar(")
        else None
    )
    parse_scalar = _text if max_length is not None else _SCALAR_PARSERS.get(datatype)
    if flag_type is None and parse_scalar is None:
        raise ValueError(f"Unsupported OMOP field type {datatype!r} for {name}.")

    def parse(value: str) -> Any:
        if not value and not required:
            return None
        _text(value)
        if flag_type is not None:
            return flag_type(value).value
        if max_length is not None and len(value) > max_length:
            raise ValueError(f"expected at most {max_length} characters")
        assert parse_scalar is not None
        return parse_scalar(value)

    return _Column(name, parse)


def _cdm_columns() -> dict[str, list[_Column]]:
    columns: dict[str, list[_Column]] = {table: [] for table in _MODELS}
    with FIELD_LEVEL_CSV.open("r", encoding="utf-8-sig") as stream:
        for field in csv.DictReader(stream):
            table = field["cdmTableName"].lower()
            if table in columns:
                columns[table].append(_cdm_column(field))
    return columns


_PROVENANCE_FIELDS = _cols(
    ("confidence", _optional_float),
    ("predicate_id", _optional_text),
    ("mapping_justification", _optional_text),
    ("mapping_provider", _optional_text),
    ("author_id", _optional_text),
    ("author_label", _optional_text),
    ("reviewer_id", _optional_text),
    ("reviewer_label", _optional_text),
    ("mapping_tool", _optional_text),
    ("mapping_tool_version", _optional_text),
)
_PROVENANCE_FILES: tuple[
    tuple[Literal["concept", "relationship"], str, tuple[_Column, ...]], ...
] = (
    ("concept", "concept_metadata.csv", _cols(("concept_id", _integer), ("concept_code", _text))),
    (
        "relationship",
        "relationship_metadata.csv",
        _cols(("concept_id_1", _integer), ("concept_id_2", _integer), ("relationship_id", _text)),
    ),
)


def _manifest_text(manifest: dict[str, Any] | None, key: str) -> str | None:
    value = manifest.get(key) if manifest is not None else None
    return str(value) if value not in (None, "") else None


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _csv_reader(stream: TextIO):
    header = stream.readline()
    delimiter = "\t" if "\t" in header else ","
    return csv.reader(chain((header,), stream), delimiter=delimiter)


def _records(path: Path) -> Iterator[tuple[int, list[str]]]:
    """Yield ``(line_number, cells)`` for each data record; line 1 is the header."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = _csv_reader(stream)
        next(reader, None)
        for cells in reader:
            yield reader.line_num, cells


def _header(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return next(_csv_reader(stream), [])


class _Intake:
    """Collects findings while one folder is read."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.findings: list[Finding] = []
        self.hashes: dict[str, str] = {}
        self.row_counts: dict[str, int] = {}
        self.files: dict[str, Path] = {}
        for path in sorted(directory.iterdir()):
            if path.is_file():
                name = path.name.lower()
                if name in self.files:
                    self.add(
                        "A-FILE-AMBIGUOUS", Severity.ERROR, "release", name,
                        f"Multiple files match {name} when case is ignored.",
                    )
                else:
                    self.files[name] = path

    def add(self, code: str, severity: Severity, table: str, key: str, message: str) -> None:
        self.findings.append(Finding(code, severity, table, key, message))

    def path(self, file_name: str) -> Path | None:
        return self.files.get(file_name.lower())

    def read_table(
        self, table: str, path: Path, columns: tuple[_Column, ...]
    ) -> list[dict[str, Any]] | None:
        """Parse one file into keyword dicts, or ``None`` when its header is unusable."""
        self.hashes[path.name] = sha256_file(path)
        header = [name.strip().lower() for name in _header(path)]
        if {"row_change_type", "attribute_modified"} & set(header):
            self.add(
                "A-PATCH-FORMAT", Severity.ERROR, table, path.name,
                "This file contains Athena release patch operations. Supply OMOP table rows.",
            )
            self.row_counts[path.name] = sum(1 for _ in _records(path))
            return None
        if len(header) != len(set(header)):
            self.add(
                "A-COLUMN-DUPLICATE", Severity.ERROR, table, path.name,
                "Column names must be unique when case is ignored.",
            )
            self.row_counts[path.name] = sum(1 for _ in _records(path))
            return None
        wanted = [column.name for column in columns]
        missing = [name for name in wanted if name not in header]
        if missing:
            self.add(
                "A-COLUMN-MISSING",
                Severity.ERROR,
                table,
                path.name,
                f"{path.name} lacks required column(s): {', '.join(missing)}.",
            )
            self.row_counts[path.name] = sum(1 for _ in _records(path))
            return None
        extra = [name for name in header if name not in wanted]
        if extra:
            self.add(
                "A-COLUMN-EXTRA",
                Severity.WARN,
                table,
                path.name,
                f"{path.name} has column(s) this layout does not read: {', '.join(extra)}.",
            )
        positions = {name: header.index(name) for name in wanted}
        rows: list[dict[str, Any]] = []
        problems = 0
        count = 0
        for line, cells in _records(path):
            count += 1
            try:
                if len(cells) != len(header):
                    raise ValueError(f"expected {len(header)} fields, found {len(cells)}")
                rows.append(
                    {
                        column.name: _parse_cell(column, cells[positions[column.name]])
                        for column in columns
                    }
                )
            except ValueError as exc:
                problems += 1
                if problems <= MAX_PARSE_FINDINGS_PER_FILE:
                    self.add("A-PARSE", Severity.ERROR, table, f"{path.name}:{line}", str(exc))
        if problems > MAX_PARSE_FINDINGS_PER_FILE:
            self.add(
                "A-PARSE",
                Severity.ERROR,
                table,
                path.name,
                f"{problems - MAX_PARSE_FINDINGS_PER_FILE} further unparseable row(s) not listed.",
            )
        self.row_counts[path.name] = count
        return rows


def _parse_cell(column: _Column, raw: str) -> Any:
    try:
        return column.parse(raw.strip())
    except ValueError as exc:
        raise ValueError(f"column {column.name}: {exc} (got {raw!r})") from None


class OmopDeltaAdapter:
    """Read a subset of OMOP vocabulary tables into transient OMOP Alchemy models."""

    layout = "omop_delta"

    def detect(self, path: Path) -> bool:
        return path.is_dir() and any(
            child.name.lower() in _TABLE_FILES and child.is_file() for child in path.iterdir()
        )

    def load(self, path: Path) -> DeltaBundle:
        if not path.is_dir():
            raise LayoutNotRecognised(f"{path} is not a folder.")
        intake = _Intake(path)
        if _TABLE_FILES.isdisjoint(intake.files):
            raise LayoutNotRecognised(f"{path} contains no supported OMOP vocabulary table files.")
        manifest = self._read_manifest(intake)

        tables = self._read_tables(intake)
        provenance = self._read_provenance(intake)

        if manifest is not None:
            self._verify_manifest(intake, manifest)

        source = SourceInfo(
            path=path,
            layout=self.layout,
            manifest=manifest,
            file_sha256=dict(sorted(intake.hashes.items())),
            findings=tuple(sorted(intake.findings)),
            release_vocabulary_id=_manifest_text(manifest, "vocabulary_id"),
            release_version=_manifest_text(manifest, "release"),
        )
        return DeltaBundle(
            source=source,
            vocabulary=tables["vocabulary"] or (),
            concept_class=tables["concept_class"] or (),
            domain=tables["domain"] or (),
            concept=tables["concept"] or (),
            relationship=tables["relationship"] or (),
            concept_relationship=tables["concept_relationship"] or (),
            concept_ancestor=tables["concept_ancestor"],
            concept_synonym=tables["concept_synonym"],
            provenance=provenance,
            drug_strength=tables["drug_strength"] or (),
        )

    @staticmethod
    def _read_tables(intake: _Intake) -> dict[str, tuple[Any, ...] | None]:
        columns = _cdm_columns()
        tables: dict[str, tuple[Any, ...] | None] = {}
        for table, model in _MODELS.items():
            files = [
                path for suffix in ("", "_delta")
                if (path := intake.path(f"{table}{suffix}.csv")) is not None
            ]
            if len(files) > 1:
                intake.add(
                    "A-FILE-AMBIGUOUS", Severity.ERROR, table, table,
                    "Supply one file per OMOP table.",
                )
            if len(files) != 1:
                tables[table] = None
                continue
            rows = intake.read_table(table, files[0], tuple(columns[table]))
            tables[table] = tuple(model(**row) for row in rows or ())
        for table, message in _UNSUPPORTED_TABLES.items():
            for suffix in ("", "_delta"):
                if (path := intake.path(f"{table}{suffix}.csv")) is not None:
                    intake.add("A-TABLE-UNSUPPORTED", Severity.ERROR, table, path.name, message)
        return tables

    @staticmethod
    def _read_provenance(intake: _Intake) -> tuple[ProvenanceRow, ...]:
        """Map ``concept_metadata.csv`` and ``relationship_metadata.csv`` onto SSSOM fields."""
        provenance: list[ProvenanceRow] = []
        for subject_type, file_name, key_columns in _PROVENANCE_FILES:
            file_path = intake.path(file_name)
            if file_path is None:
                continue
            rows = intake.read_table(
                f"provenance:{subject_type}", file_path, key_columns + _PROVENANCE_FIELDS
            )
            for row in rows or ():
                key = tuple(row.pop(column.name) for column in key_columns)
                provenance.append(ProvenanceRow(subject_type, key, **row))
        return tuple(provenance)

    @staticmethod
    def _read_manifest(intake: _Intake) -> dict[str, Any] | None:
        manifest_path = intake.path(MANIFEST)
        if manifest_path is None:
            return None
        intake.hashes[manifest_path.name] = sha256_file(manifest_path)
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            intake.add("A-MANIFEST", Severity.ERROR, "manifest", MANIFEST, f"Unreadable: {exc}.")
            return None
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
            intake.add(
                "A-MANIFEST",
                Severity.ERROR,
                "manifest",
                MANIFEST,
                "The manifest has no 'files' object to verify against.",
            )
            return None
        return manifest

    @staticmethod
    def _verify_manifest(intake: _Intake, manifest: dict[str, Any]) -> None:
        """Check each listed file against its recorded checksum and row count.

        Every file intake read must be listed too, or its content escapes the check.
        """
        listed = {name.lower() for name in manifest["files"]}
        if {"load_order", "release", "vocabulary_id"} & manifest.keys():
            OmopDeltaAdapter._verify_load_order(intake, manifest.get("load_order"), listed)
        for consumed in sorted(intake.hashes):
            if consumed.lower() != MANIFEST and consumed.lower() not in listed:
                intake.add(
                    "A-UNLISTED",
                    Severity.ERROR,
                    "manifest",
                    consumed,
                    f"{consumed} is read, but the manifest gives no checksum or row count for it.",
                )
        for name, entry in sorted(manifest["files"].items()):
            file_path = intake.path(name)
            if file_path is None:
                intake.add(
                    "A-FILE-MISSING",
                    Severity.ERROR,
                    "manifest",
                    name,
                    f"The manifest lists {name}, which is not in the folder.",
                )
                continue
            expected_hash = entry.get("sha256") if isinstance(entry, dict) else None
            expected_rows = entry.get("rows") if isinstance(entry, dict) else None
            actual_hash = intake.hashes.get(file_path.name) or sha256_file(file_path)
            if expected_hash != actual_hash:
                intake.add(
                    "A-CHECKSUM",
                    Severity.ERROR,
                    "manifest",
                    name,
                    f"sha256 is {actual_hash}; the manifest says {expected_hash}.",
                )
            actual_rows = intake.row_counts.get(file_path.name)
            if actual_rows is None:
                actual_rows = sum(1 for _ in _records(file_path))
            if type(expected_rows) is not int or expected_rows != actual_rows:
                intake.add(
                    "A-ROWCOUNT",
                    Severity.ERROR,
                    "manifest",
                    name,
                    f"{actual_rows} data row(s); the manifest says {expected_rows}.",
                )

    @staticmethod
    def _verify_load_order(intake: _Intake, load_order: Any, listed: set[str]) -> None:
        """Every file the release says to load must be present and verified.

        Without this, deleting a table file and its ``files`` entry would drop the table silently.
        """
        if (
            not isinstance(load_order, list)
            or not load_order
            or not all(isinstance(name, str) and name for name in load_order)
        ):
            intake.add(
                "A-LOAD-ORDER",
                Severity.ERROR,
                "manifest",
                "load_order",
                "The manifest has no load_order list of file names, so a missing table "
                "cannot be detected.",
            )
            return
        for name in load_order:
            if name.lower() in listed:
                continue  # the files check verifies its presence, checksum and row count
            file_path = intake.path(name)
            if file_path is None:
                intake.add(
                    "A-FILE-MISSING",
                    Severity.ERROR,
                    "manifest",
                    name,
                    f"load_order names {name}, which is not in the folder.",
                )
            elif file_path.name not in intake.hashes:  # a read file is reported as unlisted already
                intake.add(
                    "A-UNLISTED",
                    Severity.ERROR,
                    "manifest",
                    name,
                    f"load_order names {name}, but the manifest gives no checksum or row count for it.",
                )
