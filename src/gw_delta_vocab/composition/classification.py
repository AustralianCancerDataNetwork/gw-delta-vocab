"""Generate the inputs for omop-graph's public classification command."""

import csv
import hashlib
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from gw_delta_vocab.descriptor import ClosureDirection
from gw_delta_vocab.lock import canonical_json

CLASS_FILE = "predicate_classification.csv"
MAPPING_FILE = "predicate_mapping.csv"


@dataclass(frozen=True, order=True)
class ClassificationRow:
    relationship_id: str
    relationship_name: str
    kind: str
    subkind: str
    direction: ClosureDirection | None = None

    def csv_row(self) -> dict[str, str]:
        return {
            "class": self.kind,
            "subclass": self.subkind,
            "r_id": self.relationship_id,
            "r_name": self.relationship_name,
            "direction": self.direction or "",
        }


@dataclass(frozen=True)
class ClassificationFiles:
    classes: bytes
    mapping: bytes

    @property
    def sha256(self) -> str:
        inputs = {
            CLASS_FILE: hashlib.sha256(self.classes).hexdigest(),
            MAPPING_FILE: hashlib.sha256(self.mapping).hexdigest(),
        }
        return hashlib.sha256(canonical_json(inputs)).hexdigest()

    def write(self, directory: Path) -> None:
        directory.mkdir()
        (directory / CLASS_FILE).write_bytes(self.classes)
        (directory / MAPPING_FILE).write_bytes(self.mapping)


def _reader(data: bytes) -> csv.DictReader:
    return csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))


def shipped_classifications() -> ClassificationFiles:
    data = files("omop_graph").joinpath("data")
    return ClassificationFiles(
        data.joinpath(CLASS_FILE).read_bytes(), data.joinpath(MAPPING_FILE).read_bytes()
    )


def render_classifications(
    shipped: ClassificationFiles,
    rows: Sequence[ClassificationRow],
    relationship_names: Mapping[str, str],
) -> ClassificationFiles:
    class_pairs = {(row["class"], row["subclass"]) for row in _reader(shipped.classes)}
    mapping = _reader(shipped.mapping)
    header = mapping.fieldnames
    existing = {row["r_id"]: row for row in mapping}
    additions = io.StringIO(newline="")
    writer = csv.DictWriter(additions, header or (), lineterminator="\n")
    order = sorted(set(rows), key=lambda row: row.relationship_id)
    for row in order:
        rid = row.relationship_id
        if row.relationship_name != relationship_names.get(rid):
            raise ValueError(f"M4-CLASS-NAME: r_name for {rid!r} must equal relationship_name.")
        if (row.kind, row.subkind) not in class_pairs:
            raise ValueError(f"M4-CLASS-PAIR: unknown pair {row.kind!r}/{row.subkind!r} for {rid!r}.")
        entry = row.csv_row()
        if rid in existing:
            if any(existing[rid][key] != value for key, value in entry.items()):
                raise ValueError(f"M4-CLASS-CONFLICT: conflicting classifications for {rid!r}.")
            continue
        writer.writerow(entry)
        existing[rid] = entry

    appended = additions.getvalue().encode()
    separator = b"\n" if appended and not shipped.mapping.endswith(b"\n") else b""
    return ClassificationFiles(shipped.classes, shipped.mapping + separator + appended)
