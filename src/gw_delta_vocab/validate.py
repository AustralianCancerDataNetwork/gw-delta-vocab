"""Validate a delta bundle against its descriptor, the host and installed layers.

``validate`` is a pure function of its inputs: all host access goes through the
``HostVocabView`` it is given.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from omop_alchemy.cdm.model.vocabulary import Concept, Concept_Relationship
from sqlalchemy import inspect

from gw_delta_vocab.adapters.host import HostConcept, HostVocabView
from gw_delta_vocab.ancestry import Ancestry, build_ancestry, hierarchy_directions
from gw_delta_vocab.closure import (
    HierarchyBuildError,
    StructureRow,
    build_structure_closure,
)
from gw_delta_vocab.descriptor import Descriptor, OverrideType
from gw_delta_vocab.model import (
    CUSTOM_CONCEPT_FLOOR,
    DeltaBundle,
    Finding,
    Severity,
)
from gw_delta_vocab.reserved import KnownLayer, ReservedBlock, load_reserved_blocks

#: Host metadata rows a layer may not redefine; touching one is a ``metadata`` override.
HOST_METADATA_VOCABULARY_IDS = frozenset({"None"})
MAPS_TO = "Maps to"
_SEVERITY_RANK = {Severity.ERROR: 0, Severity.WARN: 1, Severity.INFO: 2}


@dataclass(frozen=True)
class ValidationReport:
    layer: str
    layout: str
    host_vocabulary_version: str
    bundle_sha256: str
    findings: tuple[Finding, ...]
    ancestry: Ancestry | None = field(default=None, repr=False, compare=False)
    structure: tuple[StructureRow, ...] = field(default=(), repr=False, compare=False)

    def count(self, severity: Severity) -> int:
        return sum(1 for finding in self.findings if finding.severity is severity)

    @property
    def ok(self) -> bool:
        return self.count(Severity.ERROR) == 0

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def codes(self, severity: Severity | None = None) -> Counter[str]:
        return Counter(
            f.code for f in self.findings if severity is None or f.severity is severity
        )

    def with_finding(self, finding: Finding) -> ValidationReport:
        return replace(self, findings=tuple(sorted((*self.findings, finding), key=_finding_order)))

    def as_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "layout": self.layout,
            "host_vocabulary_version": self.host_vocabulary_version,
            "bundle_sha256": self.bundle_sha256,
            "summary": {severity.value: self.count(severity) for severity in Severity},
            "findings": [finding.as_dict() for finding in self.findings],
        }


def _finding_order(finding: Finding) -> tuple[int, str, str, str]:
    return _SEVERITY_RANK[finding.severity], finding.code, finding.table, finding.key


def validate(
    bundle: DeltaBundle,
    descriptor: Descriptor,
    host: HostVocabView,
    known_layers: Sequence[KnownLayer] = (),
    reserved_ranges: Sequence[ReservedBlock] | None = None,
) -> ValidationReport:
    blocks = load_reserved_blocks() if reserved_ranges is None else tuple(reserved_ranges)
    run = _Run(bundle, descriptor, host, tuple(known_layers), tuple(blocks))
    findings = run.execute()
    report = ValidationReport(
        layer=descriptor.layer_key,
        layout=bundle.source.layout,
        host_vocabulary_version=run.host_version,
        bundle_sha256=bundle.source.bundle_sha256,
        findings=tuple(sorted(findings, key=_finding_order)),
    )

    return _validate_graphs(report, run) if report.ok else report


def _validate_graphs(report: ValidationReport, run: _Run) -> ValidationReport:
    try:
        ancestry = build_ancestry(
            run.bundle, run.d, run.host, foreign_concepts=run.other_layer_concepts
        )
    except HierarchyBuildError as exc:
        report = report.with_finding(
            Finding(exc.code, Severity.ERROR, "concept_ancestor", report.layer, str(exc))
        )
    else:
        report = replace(
            report,
            ancestry=ancestry,
            findings=tuple(sorted((*report.findings, *ancestry.findings), key=_finding_order)),
        )

    try:
        structure = build_structure_closure(run.bundle, run.d, run.host)
    except HierarchyBuildError as exc:
        return report.with_finding(
            Finding(exc.code, Severity.ERROR, "structure_closure", report.layer, str(exc))
        )
    return replace(report, structure=structure)


@dataclass(frozen=True)
class _Namespace:
    """One namespace table: its rows ``(id, metadata concept_id)`` and the host's ids."""

    table: str
    suffix: str
    attribute: str
    host_ids: frozenset[str]
    rows: tuple[tuple[str, int], ...]


def _edge(row: Concept_Relationship) -> str:
    return f"{row.concept_id_1} {row.relationship_id} {row.concept_id_2}"


class _Run:
    """State for one validation. Each ``_check_*`` method appends findings."""

    def __init__(
        self,
        bundle: DeltaBundle,
        descriptor: Descriptor,
        host: HostVocabView,
        known_layers: tuple[KnownLayer, ...],
        blocks: tuple[ReservedBlock, ...],
    ) -> None:
        self.bundle = bundle
        self.d = descriptor
        self.host = host
        self.known_layers = known_layers
        self.blocks = blocks
        self.findings: list[Finding] = list(bundle.source.findings)
        self.host_version = host.vocabulary_version()

        self.layer_concepts: dict[int, Concept] = {}
        for concept in bundle.concept:
            self.layer_concepts.setdefault(concept.concept_id, concept)
        self.layer_classes = {row.concept_class_id for row in bundle.concept_class}
        self.host_relationships = host.relationships()
        self.layer_relationships = {row.relationship_id: row for row in bundle.relationship}
        self.ancestry_directions: dict[str, bool] = {}
        try:
            self.ancestry_directions = hierarchy_directions(
                descriptor.hierarchy, self.host_relationships | self.layer_relationships,
            )
        except HierarchyBuildError as exc:
            self.add(exc.code, Severity.ERROR, "concept_ancestor", descriptor.layer_key, str(exc))

        self.other_layer_concepts = frozenset().union(*(k.concept_ids for k in known_layers))
        self.host_concepts = host.concepts(set(self.layer_concepts) | self._referenced_ids())
        self.new_concepts = {
            cid
            for cid in self.layer_concepts
            if cid not in self.host_concepts and cid not in self.other_layer_concepts
        }
        self.owned: set[int] = set()

    # -- helpers ---------------------------------------------------------------

    def add(self, code: str, severity: Severity, table: str, key: Any, message: str) -> None:
        self.findings.append(Finding(code, severity, table, str(key), message))

    def _referenced_ids(self) -> set[int]:
        b = self.bundle
        ids = {i for row in b.concept_relationship for i in (row.concept_id_1, row.concept_id_2)}
        ids |= {i for row in b.concept_ancestor or () for i in (row.ancestor_concept_id, row.descendant_concept_id)}
        ids |= {i for row in b.concept_synonym or () for i in (row.concept_id, row.language_concept_id)}
        ids |= {row.vocabulary_concept_id for row in b.vocabulary}
        ids |= {row.concept_class_concept_id for row in b.concept_class}
        ids |= {row.relationship_concept_id for row in b.relationship}
        ids |= {row.domain_concept_id for row in b.domain}
        ids |= {
            concept_id
            for row in b.drug_strength
            for concept_id in (
                row.drug_concept_id,
                row.ingredient_concept_id,
                row.amount_unit_concept_id,
                row.numerator_unit_concept_id,
                row.denominator_unit_concept_id,
            )
            if concept_id is not None
        }
        ids |= {
            concept_id
            for row in b.source_to_concept_map
            for concept_id in (row.source_concept_id, row.target_concept_id)
            if concept_id != 0
        }
        return ids

    def reverse_of(self, relationship_id: str) -> str | None:
        if relationship_id in self.layer_relationships:
            return self.layer_relationships[relationship_id].reverse_relationship_id
        host = self.host_relationships.get(relationship_id)
        return host.reverse_relationship_id if host is not None else None

    def class_of(self, concept_id: int) -> str | None:
        concept = self.layer_concepts.get(concept_id)
        if concept is not None:
            return concept.concept_class_id
        host = self.host_concepts.get(concept_id)
        return host.concept_class_id if host is not None else None

    def is_valid(self, concept_id: int) -> bool:
        concept = self.layer_concepts.get(concept_id)
        if concept is not None:
            return concept.is_valid
        host = self.host_concepts.get(concept_id)
        return host is not None and host.invalid_reason is None

    def declared_semantics(self, relationship_id: str) -> str | None:
        """The declared relationship_id covering this one or its inverse, if any."""
        semantics = self.d.relationship_semantics
        if relationship_id in semantics:
            return relationship_id
        reverse = self.reverse_of(relationship_id)
        return reverse if reverse in semantics else None

    def override(self, kind: OverrideType, table: str, key: Any, message: str) -> None:
        if kind in self.d.overrides.allow:
            self.add(f"J-OVERRIDE-{kind}", Severity.INFO, table, key, f"Declared override: {message}")
        else:
            self.add(
                f"J-OVERRIDE-{kind}",
                Severity.ERROR,
                table,
                key,
                f"{message} The descriptor does not allow '{kind}' overrides.",
            )

    def active_valid_rows(self) -> Iterable[Concept_Relationship]:
        for row in self.bundle.concept_relationship:
            if row.is_valid and self.is_valid(row.concept_id_1) and self.is_valid(row.concept_id_2):
                yield row

    # -- checks ----------------------------------------------------------------

    def execute(self) -> list[Finding]:
        self._check_release_identity()
        self._check_duplicates()
        self._check_concepts()
        self._check_ranges()
        self._check_namespaces()
        self._check_concept_namespaces()
        self._check_relationship_ids()
        self._check_inverses()
        self._check_references()
        self._check_flags()
        self._check_overrides()
        self._lint_relationship_usage()
        self._lint_attribute_standard()
        self._lint_duplicate_names()
        self.add(
            "B-HOST-VERSION",
            Severity.INFO,
            "vocabulary",
            "None",
            f"Validated against host vocabulary version {self.host_version}.",
        )
        return self.findings

    def _check_release_identity(self) -> None:
        """The descriptor must describe this release, so the layer key can be trusted."""
        source, layer = self.bundle.source, self.d.layer
        vocabulary, version = source.release_vocabulary_id, source.release_version
        manifest = source.manifest or {}
        identity_declared = bool({"vocabulary_id", "release"} & manifest.keys())
        if identity_declared and (vocabulary is None or version is None):
            self.add(
                "A-RELEASE-ID",
                Severity.ERROR,
                "manifest",
                self.d.layer_key,
                "The release does not state its vocabulary_id and release, "
                f"so the descriptor's {self.d.layer_key} cannot be confirmed.",
            )
        if vocabulary is not None and vocabulary not in self.d.namespaces.vocabulary_ids:
            self.add(
                "A-RELEASE-ID",
                Severity.ERROR,
                "manifest",
                f"vocabulary_id={vocabulary}",
                f"The release is vocabulary '{vocabulary}', which the descriptor's "
                "namespaces.vocabulary_ids does not list.",
            )
        if version is not None and version != layer.version:
            self.add(
                "A-RELEASE-ID",
                Severity.ERROR,
                "manifest",
                f"release={version}",
                f"The release is version '{version}', but the descriptor says '{layer.version}'.",
            )

    def _check_duplicates(self) -> None:
        b = self.bundle
        keyed: list[tuple[str, Iterable[Any]]] = [
            ("vocabulary", (r.vocabulary_id for r in b.vocabulary)),
            ("concept_class", (r.concept_class_id for r in b.concept_class)),
            ("domain", (r.domain_id for r in b.domain)),
            ("concept", (r.concept_id for r in b.concept)),
            ("relationship", (r.relationship_id for r in b.relationship)),
            ("concept_relationship", (_edge(r) for r in b.concept_relationship)),
            (
                "concept_ancestor",
                (f"{r.ancestor_concept_id}>{r.descendant_concept_id}" for r in b.concept_ancestor or ()),
            ),
            (
                "concept_synonym",
                (
                    f"{r.concept_id}|{r.concept_synonym_name}|{r.language_concept_id}"
                    for r in b.concept_synonym or ()
                ),
            ),
            ("drug_strength", ((r.drug_concept_id, r.ingredient_concept_id) for r in b.drug_strength)),
            (
                "source_to_concept_map",
                ((r.source_code, r.source_concept_id, r.source_vocabulary_id, r.target_concept_id)
                 for r in b.source_to_concept_map),
            ),
            ("provenance", (f"{r.subject_type}:{r.subject_key}" for r in b.provenance)),
        ]
        for table, keys in keyed:
            for key, count in sorted(Counter(keys).items(), key=lambda item: str(item[0])):
                if count > 1:
                    self.add("B-DUP", Severity.ERROR, table, key, f"Key appears {count} times.")

    def _check_concepts(self) -> None:
        for concept_id, concept in sorted(self.layer_concepts.items()):
            host = self.host_concepts.get(concept_id)
            if host is not None or concept_id in self.other_layer_concepts:
                owner = (
                    f"host {host.vocabulary_id} concept '{host.concept_name}'"
                    if host is not None
                    else "another installed layer"
                )
                self.override(
                    "concept_attr",
                    "concept",
                    concept_id,
                    f"CONCEPT row for {concept_id}, which belongs to {owner}.",
                )
            elif concept_id < CUSTOM_CONCEPT_FLOOR:
                self.add(
                    "B-RANGE-FLOOR",
                    Severity.ERROR,
                    "concept",
                    concept_id,
                    f"'{concept.concept_name}' is below {CUSTOM_CONCEPT_FLOOR:,}.",
                )
            elif not self.d.in_range(concept_id):
                low, high = self.d.ids.range
                self.add(
                    "B-RANGE-DECL",
                    Severity.ERROR,
                    "concept",
                    concept_id,
                    f"'{concept.concept_name}' is outside the declared range {low}-{high}.",
                )
            else:
                self.owned.add(concept_id)

    def _check_ranges(self) -> None:
        low, high = self.d.ids.range
        takeover = self.d.ids.takes_over_block
        taken = next((block for block in self.blocks if block.name == takeover), None)
        if takeover is not None and taken is None:
            self.add(
                "B-RANGE-RESERVED",
                Severity.WARN,
                "descriptor",
                takeover,
                f"ids.takes_over_block names '{takeover}', which is not a known reserved block.",
            )
        for block in self.blocks:
            if not block.intersects(low, high):
                continue
            span = f"{block.start}-{block.end}, {block.status}"
            if block is taken:
                self.add(
                    "B-RANGE-RESERVED",
                    Severity.INFO,
                    "descriptor",
                    block.name,
                    f"Declared takeover of reserved block {block.name} ({span}). "
                    "A layer using that block cannot be installed alongside this one.",
                )
            else:
                self.add(
                    "B-RANGE-RESERVED",
                    Severity.WARN,
                    "descriptor",
                    block.name,
                    f"The range {low}-{high} intersects reserved block {block.name} ({span}).",
                )
        for layer in self.known_layers:
            if not layer.overlaps(low, high):
                continue
            message = (
                f"The range {low}-{high} overlaps installed layer {layer.key} "
                f"({layer.id_range[0]}-{layer.id_range[1]})."
            )
            if taken is not None and taken.intersects(*layer.id_range):
                message += (
                    f" This layer declares a takeover of {taken.name}, so the two layers are "
                    "mutually exclusive: uninstall one first."
                )
            self.add("B-RANGE-LAYER", Severity.ERROR, "descriptor", layer.key, message)

    def _check_namespaces(self) -> None:
        b = self.bundle
        spaces = (
            _Namespace(
                "vocabulary",
                "VOCAB",
                "vocabulary_ids",
                frozenset(self.host.vocabulary_ids()),
                tuple((r.vocabulary_id, r.vocabulary_concept_id) for r in b.vocabulary),
            ),
            _Namespace(
                "concept_class",
                "CLASS",
                "concept_class_ids",
                frozenset(self.host.concept_class_ids()),
                tuple((r.concept_class_id, r.concept_class_concept_id) for r in b.concept_class),
            ),
            _Namespace(
                "relationship",
                "REL",
                "relationship_ids",
                frozenset(self.host_relationships),
                tuple((r.relationship_id, r.relationship_concept_id) for r in b.relationship),
            ),
            _Namespace(
                "domain",
                "DOMAIN",
                "domain_ids",
                frozenset(self.host.domain_ids()),
                tuple((r.domain_id, r.domain_concept_id) for r in b.domain),
            ),
        )
        for space in spaces:
            for item_id, metadata_concept in space.rows:
                self._check_namespace_row(space, item_id, metadata_concept)

    def _check_namespace_row(self, space: _Namespace, item_id: str, metadata_concept: int) -> None:
        table, suffix, attribute, host_ids = space.table, space.suffix, space.attribute, space.host_ids
        declared: tuple[str, ...] = getattr(self.d.namespaces, attribute)
        if table == "vocabulary" and item_id in HOST_METADATA_VOCABULARY_IDS and item_id in host_ids:
            self.override(
                "metadata",
                table,
                item_id,
                f"VOCABULARY row '{item_id}' rewrites a host metadata row.",
            )
            return
        owners = [
            layer.key
            for layer in self.known_layers
            if item_id in getattr(layer, attribute)
        ]
        if item_id in host_ids or owners:
            where = "the host" if item_id in host_ids else ", ".join(owners)
            self.add(
                f"B-NS-{suffix}",
                Severity.ERROR,
                table,
                item_id,
                f"'{item_id}' is already defined by {where}.",
            )
            return
        if item_id not in declared:
            self.add(
                "B-NS-UNDECLARED",
                Severity.ERROR,
                table,
                item_id,
                f"'{item_id}' is defined here but not listed in namespaces.{attribute}.",
            )
        if metadata_concept in self.owned:
            self.add(
                "B-META-OWN",
                Severity.INFO,
                "concept",
                metadata_concept,
                f"Metadata concept for {table} '{item_id}' is the layer's own.",
            )

    def _check_concept_namespaces(self) -> None:
        vocabularies = self.host.vocabulary_ids() | {r.vocabulary_id for r in self.bundle.vocabulary}
        classes = self.host.concept_class_ids() | self.layer_classes
        domains = self.host.domain_ids() | {r.domain_id for r in self.bundle.domain}
        missing: dict[tuple[str, str], int] = Counter()
        for concept in self.layer_concepts.values():
            for column, value, known in (
                ("vocabulary_id", concept.vocabulary_id, vocabularies),
                ("concept_class_id", concept.concept_class_id, classes),
                ("domain_id", concept.domain_id, domains),
            ):
                if value not in known:
                    missing[(column, value)] += 1
        for (column, value), count in sorted(missing.items()):
            self.add(
                "B-REF-NAMESPACE",
                Severity.ERROR,
                "concept",
                f"{column}={value}",
                f"{count} concept(s) use {column} '{value}', defined by neither the host nor the layer.",
            )

    def _check_relationship_ids(self) -> None:
        known = set(self.host_relationships) | set(self.layer_relationships)
        used = Counter(row.relationship_id for row in self.bundle.concept_relationship)
        for relationship_id, count in sorted(used.items()):
            if relationship_id not in known:
                self.add(
                    "B-REL-UNKNOWN",
                    Severity.ERROR,
                    "concept_relationship",
                    relationship_id,
                    f"{count} row(s) use a relationship_id defined by neither the host nor the layer.",
                )
        for row in self.bundle.relationship:
            if row.reverse_relationship_id not in known:
                self.add(
                    "B-REL-UNKNOWN",
                    Severity.ERROR,
                    "relationship",
                    row.relationship_id,
                    f"reverse_relationship_id '{row.reverse_relationship_id}' is not defined.",
                )

    def _check_inverses(self) -> None:
        mapper = inspect(Concept_Relationship)
        active: dict[tuple[int, int, str], bool] = {}
        for row in self.bundle.concept_relationship:
            key = mapper.primary_key_from_instance(row)
            active[key] = active.get(key, False) or row.is_valid
        for row in self.bundle.concept_relationship:
            reverse = self.reverse_of(row.relationship_id)
            if reverse is None:
                continue
            inverse = (row.concept_id_2, row.concept_id_1, reverse)
            if inverse not in active:
                problem = "No inverse row"
            elif row.is_valid and not active[inverse]:
                problem = "The edge is active but its inverse is deprecated:"
            else:
                continue
            self.add(
                "B-REL-INVERSE",
                Severity.ERROR,
                "concept_relationship",
                _edge(row),
                f"{problem} {row.concept_id_2} {reverse} {row.concept_id_1}.",
            )

    def _check_references(self) -> None:
        external = sorted(self._referenced_ids() - set(self.layer_concepts))
        missing = [
            cid for cid in external if cid not in self.host_concepts and cid not in self.other_layer_concepts
        ]
        for concept_id in missing:
            self.add(
                "B-REF-MISSING",
                Severity.ERROR,
                "concept_relationship",
                concept_id,
                "Referenced concept_id is in neither the layer, the host nor an installed layer.",
            )
        for concept_id in external:
            host = self.host_concepts.get(concept_id)
            if host is not None and host.invalid_reason is not None:
                self.add(
                    "B-REF-INVALID",
                    Severity.WARN,
                    "concept_relationship",
                    concept_id,
                    f"Referenced host concept '{host.concept_name}' has invalid_reason "
                    f"'{host.invalid_reason}'.",
                )
        status = "all present" if not missing else f"{len(missing)} missing"
        self.add(
            "B-EXT-COUNT",
            Severity.INFO,
            "concept_relationship",
            str(len(external)),
            f"{len(external)} external concept(s) referenced; {status}.",
        )

    def _check_flags(self) -> None:
        for row in self.bundle.concept_relationship:
            if row.relationship_id != MAPS_TO or not row.is_valid:
                continue
            source = self.layer_concepts.get(row.concept_id_1)
            if source is None:
                continue
            if source.standard_concept == "C":
                self.add(
                    "B-FLAG-C-MAPS",
                    Severity.ERROR,
                    "concept_relationship",
                    _edge(row),
                    "A classification concept has an outgoing 'Maps to'.",
                )
            elif source.standard_concept == "S" and row.concept_id_2 != row.concept_id_1:
                self.add(
                    "B-FLAG-S-MAPS",
                    Severity.ERROR,
                    "concept_relationship",
                    _edge(row),
                    "A standard concept maps to a concept other than itself.",
                )
        for concept_id, concept in sorted(self.layer_concepts.items()):
            if concept.invalid_reason == "D" and concept.standard_concept is not None:
                self.add(
                    "B-FLAG-DEPRECATED",
                    Severity.ERROR,
                    "concept",
                    concept_id,
                    f"Deprecated concept is flagged '{concept.standard_concept}'.",
                )

    def _check_overrides(self) -> None:
        for row in self.bundle.concept_relationship:
            self._classify_relationship_row(row)
        for row in self.bundle.concept_ancestor or ():
            if row.descendant_concept_id not in self.new_concepts:
                self.override(
                    "ancestry",
                    "concept_ancestor",
                    f"{row.ancestor_concept_id}>{row.descendant_concept_id}",
                    "Ancestor row for a descendant the layer does not own.",
                )
        for row in self.bundle.concept_synonym or ():
            if row.concept_id not in self.new_concepts:
                self.override(
                    "synonym_foreign",
                    "concept_synonym",
                    f"{row.concept_id}|{row.concept_synonym_name}",
                    "Synonym for a concept the layer does not own.",
                )

    def _classify_relationship_row(self, row: Concept_Relationship) -> None:
        """Report added or deprecated foreign edges and ancestry overrides."""
        first_new = row.concept_id_1 in self.new_concepts
        second_new = row.concept_id_2 in self.new_concepts
        if not first_new and not second_new:
            kind: OverrideType = (
                "relationship_add_foreign" if row.is_valid else "relationship_deprecate"
            )
            verb = "Adds" if row.is_valid else "Deprecates"
            self.override(
                kind,
                "concept_relationship",
                _edge(row),
                f"{verb} a relationship between two concepts the layer does not own.",
            )
        elif first_new != second_new and row.is_valid:
            direction = self.ancestry_directions.get(row.relationship_id)
            if direction is first_new:
                self.override(
                    "ancestry",
                    "concept_relationship",
                    _edge(row),
                    "Places a concept the layer does not own under a layer concept.",
                )

    def _lint_relationship_usage(self) -> None:
        """B-LINT-REL-USAGE: host relationship IDs used between new class pairs."""
        pairs = self._host_relationship_class_pairs()
        groups: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for relationship_id in sorted(pairs):
            novel = self._novel_pairs(relationship_id, pairs)
            if not novel:
                continue
            reverse = self.reverse_of(relationship_id) or relationship_id
            canonical = self.declared_semantics(relationship_id) or min(relationship_id, reverse)
            if canonical != relationship_id:
                novel = {(b, a) for a, b in novel}
            groups[canonical] |= novel

        for canonical, novel in sorted(groups.items()):
            shown = ", ".join(f"{a} → {b}" for a, b in sorted(novel))
            declared = self.d.relationship_semantics.get(canonical)
            if declared is not None:
                self.add(
                    "B-LINT-REL-USAGE",
                    Severity.INFO,
                    "concept_relationship",
                    canonical,
                    f"Declared divergent use ({declared.meaning}): {shown}.",
                )
            else:
                self.add(
                    "B-LINT-REL-USAGE",
                    Severity.WARN,
                    "concept_relationship",
                    canonical,
                    f"Class pairs the host never uses with '{canonical}': {shown}. "
                    "Declare the meaning in [relationship_semantics] if intended.",
                )

    def _host_relationship_class_pairs(self) -> dict[str, set[tuple[str, str]]]:
        """Class pairs per host relationship_id over active rows between valid concepts.

        Pairs involving a class the layer itself defines are left out: the host
        has no evidence about them.
        """
        pairs: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for row in self.active_valid_rows():
            if row.relationship_id not in self.host_relationships:
                continue
            first, second = self.class_of(row.concept_id_1), self.class_of(row.concept_id_2)
            if first is None or second is None:
                continue
            if first in self.layer_classes or second in self.layer_classes:
                continue
            pairs[row.relationship_id].add((first, second))
        return pairs

    def _novel_pairs(
        self, relationship_id: str, pairs: dict[str, set[tuple[str, str]]]
    ) -> set[tuple[str, str]]:
        used = pairs.get(relationship_id, set())
        if not used:
            return set()
        host_pairs = {
            (t.source_class_id, t.target_class_id)
            for t in self.host.relationship_usage(relationship_id)
        }
        return used - host_pairs

    def _lint_attribute_standard(self) -> None:
        """B-LINT-ATTR-STANDARD: a standard layer concept where the host targets non-standard parts."""
        flagged: dict[int, tuple[str, str]] = {}
        for row in self.active_valid_rows():
            target = self.layer_concepts.get(row.concept_id_2)
            relationship_id = row.relationship_id
            if (
                target is None
                or row.concept_id_2 not in self.new_concepts
                or target.standard_concept != "S"
                or relationship_id not in self.host_relationships
                or self.declared_semantics(relationship_id) is not None
                or row.concept_id_2 in flagged
            ):
                continue
            source_class = self.class_of(row.concept_id_1)
            if source_class is None or source_class in self.layer_classes:
                continue
            triples = [
                t
                for t in self.host.relationship_usage(relationship_id)
                if t.source_class_id == source_class
            ]
            if triples and all(t.target_standard is None for t in triples):
                flagged[row.concept_id_2] = (relationship_id, source_class)
        for concept_id, (relationship_id, source_class) in sorted(flagged.items()):
            self.add(
                "B-LINT-ATTR-STANDARD",
                Severity.WARN,
                "concept",
                concept_id,
                f"'{self.layer_concepts[concept_id].concept_name}' is standard, but the host's "
                f"'{relationship_id}' targets from {source_class} concepts are all non-standard.",
            )

    def _lint_duplicate_names(self) -> None:
        """B-LINT-DUP-NAME: exact, case-insensitive name matches with host standard concepts."""
        candidates = [
            self.layer_concepts[cid]
            for cid in sorted(self.new_concepts)
            if self.layer_concepts[cid].standard_concept == "S" and self.layer_concepts[cid].is_valid
        ]
        matches = self.host.standard_concepts_named(c.concept_name for c in candidates)
        for concept in candidates:
            for host in matches.get(concept.concept_name.lower(), ()):
                if host.domain_id != concept.domain_id:
                    continue
                self._report_duplicate(concept, host)

    def _report_duplicate(self, concept: Concept, host: HostConcept) -> None:
        key = f"{concept.concept_id}~{host.concept_id}"
        pair = f"'{concept.concept_name}' {concept.concept_id} and {host.vocabulary_id} {host.concept_id}"
        if self.d.supersession_covers(host.vocabulary_id, host.concept_class_id, host.concept_id):
            self.add(
                "B-LINT-DUP-NAME",
                Severity.INFO,
                "concept",
                key,
                f"Declared supersession: {pair}.",
            )
        else:
            self.add(
                "B-LINT-DUP-NAME",
                Severity.WARN,
                "concept",
                key,
                f"Same name and domain as a host standard concept: {pair}.",
            )
