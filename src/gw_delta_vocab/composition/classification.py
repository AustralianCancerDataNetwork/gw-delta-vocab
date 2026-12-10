"""Generate the inputs for omop-graph's public classification command."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from omop_alchemy.cdm.model.vocabulary import Relationship
from omop_graph.cli import packaged_predicate_csv_dir
from omop_graph.extensions.classification_data import (
    ClassificationDataError,
    check_mapping,
    check_mapping_against_cdm,
    read_classification_files,
)
from omop_graph.extensions.relationship_classification import (
    HierarchyDirection,
    PredicateKind,
    RelationshipClass,
    RelationshipMapping,
)
from pandas import DataFrame
from sqlalchemy import select
from sqlalchemy.orm import Session

from gw_delta_vocab.descriptor import Descriptor
from gw_delta_vocab.lock import canonical_json
from gw_delta_vocab.model import Finding, Severity

CLASS_FILE = "predicate_classification.csv"
MAPPING_FILE = "predicate_mapping.csv"


@dataclass(frozen=True, order=True)
class ClassificationRow:
    relationship_id: str
    relationship_name: str
    kind: PredicateKind
    subkind: str
    direction: HierarchyDirection | None = None
    generalises: bool = False

    def csv_row(self) -> dict[str, str]:
        return {
            "class": self.kind.value,
            "subclass": self.subkind,
            "r_id": self.relationship_id,
            "r_name": self.relationship_name,
            "direction": self.direction.value if self.direction is not None else "",
            "generalises": str(self.generalises).lower(),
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


def _frames(
    rows: Sequence[ClassificationRow],
    classes: DataFrame,
    base: DataFrame,
) -> tuple[DataFrame, DataFrame]:
    entries = DataFrame(
        [row.csv_row() for row in rows],
        columns=["r_id", "r_name", "class", "subclass", "direction", "generalises"],
    ).rename(columns={
        "r_id": "relationship_id", "class": "predicate_kind", "subclass": "predicate_subkind",
    })
    entries["direction"] = entries["direction"].replace("", None)
    entries["generalises"] = entries["generalises"].eq("true")
    check_mapping(entries, classes)
    from pandas import concat

    return classes, concat([base, entries], ignore_index=True)


def classification_findings(
    descriptor: Descriptor, relationships: Mapping[str, Relationship]
) -> tuple[Finding, ...]:
    """Check new relationship classifications using omop-graph's validation."""
    unknown = descriptor.relationship_classes.keys() - relationships.keys()
    missing = relationships.keys() - descriptor.relationship_classes.keys()
    problems = [
        Finding(
            "RELATIONSHIP_CLASSIFICATION_INVALID", Severity.ERROR, "descriptor", rid,
            "Classification must refer to a relationship defined by this release.",
        ) for rid in sorted(unknown)
    ]
    problems.extend(
        Finding(
            "RELATIONSHIP_CLASSIFICATION_INVALID", Severity.ERROR, "relationship", rid,
            "Each new relationship requires a classification.",
        ) for rid in sorted(missing)
    )
    if problems or not relationships:
        return tuple(problems)
    classes, base = read_classification_files(packaged_predicate_csv_dir())
    rows = tuple(
        ClassificationRow(rid, relationships[rid].relationship_name, spec.kind, spec.subkind,
                          spec.direction, spec.generalises)
        for rid, spec in descriptor.relationship_classes.items()
    )
    try:
        _, mapping = _frames(rows, classes, base.iloc[0:0])
        check_mapping_against_cdm(mapping, {
            rid: (row.relationship_name, row.reverse_relationship_id) for rid, row in relationships.items()
        }, strict=True)
    except (ClassificationDataError, RuntimeError) as exc:
        return (Finding(
            "RELATIONSHIP_CLASSIFICATION_INVALID", Severity.ERROR, "descriptor",
            "relationship_classes", str(exc),
        ),)
    return ()


def profile_classifications(
    session: Session, rows: Sequence[ClassificationRow], *, preserve_host: bool,
) -> ClassificationFiles:
    """Combine the host classification with validated layer classifications."""
    packaged_classes, packaged_mapping = read_classification_files(packaged_predicate_csv_dir())
    relationships = {
        row.relationship_id: row.relationship_name
        for row in session.scalars(select(Relationship))
    }
    if preserve_host:
        host_classes = DataFrame([
            {
                "predicate_kind": row.predicate_kind.value, "predicate_subkind": row.predicate_subkind,
                "description": row.description, "semantics": row.semantics, "inference": row.inference,
            } for row in session.scalars(select(RelationshipClass))
        ], columns=list(packaged_classes.columns))
        host_mapping = DataFrame([
            {
                "relationship_id": row.relationship_id, "r_name": relationships[row.relationship_id],
                "predicate_kind": row.predicate_kind.value, "predicate_subkind": row.predicate_subkind,
                "direction": row.direction.value if row.direction is not None else None,
                "generalises": row.generalises,
            } for row in session.scalars(select(RelationshipMapping))
        ], columns=list(packaged_mapping.columns))
        from pandas import concat

        classes = concat([host_classes, packaged_classes]).drop_duplicates(
            subset=["predicate_kind", "predicate_subkind"], keep="first"
        )
        mapping = host_mapping
    else:
        classes = packaged_classes
        mapping = packaged_mapping.loc[packaged_mapping["relationship_id"].isin(relationships)]
        mapping = mapping.assign(r_name=mapping["relationship_id"].map(relationships))
    classes, mapping = _frames(rows, classes, mapping)
    classes = classes.rename(columns={"predicate_kind": "class", "predicate_subkind": "subclass"})
    mapping = mapping.rename(columns={
        "relationship_id": "r_id", "predicate_kind": "class", "predicate_subkind": "subclass",
    })
    return ClassificationFiles(
        classes.sort_values(["class", "subclass"]).to_csv(index=False, lineterminator="\n").encode(),
        mapping.sort_values(["r_id", "class", "subclass"]).to_csv(index=False, lineterminator="\n").encode(),
    )
