"""Resolve the host retirements explicitly requested by layer crosswalks."""

from collections import defaultdict
from collections.abc import Mapping

from omop_alchemy.cdm.model.vocabulary import Concept

from gw_delta_vocab.descriptor import Descriptor
from gw_delta_vocab.model import DeltaBundle, Finding, Severity
from gw_delta_vocab.ownership import Ownership


def check_supersession(
    bundle: DeltaBundle, descriptor: Descriptor, host: Mapping[int, Concept], ownership: Ownership,
) -> tuple[dict[int, int], tuple[Finding, ...]]:
    """Resolve only active crosswalks from host standard concepts within scope."""
    standards = {row.concept_id for row in bundle.concept if row.is_standard} & ownership.eligible
    targets: dict[int, set[int]] = defaultdict(set)
    for row in bundle.concept_relationship:
        if row.is_valid and row.relationship_id == "Maps to" and row.concept_id_2 in standards:
            candidate = host.get(row.concept_id_1)
            if candidate is not None and candidate.is_standard and candidate.is_valid:
                targets[row.concept_id_1].add(row.concept_id_2)

    replacements = {}
    findings = []
    for cid, matches in sorted(targets.items()):
        concept = host[cid]
        if not descriptor.supersession_covers(concept.vocabulary_id, concept.concept_class_id, cid):
            findings.append(Finding(
                "SUPERSESSION_OUT_OF_SCOPE", Severity.ERROR, "concept_relationship", str(cid),
                f"Maps to would retire host standard concept {cid} outside the declared supersession scope.",
            ))
            continue
        if len(matches) != 1:
            findings.append(Finding(
                "SUPERSESSION_CROSSWALK_AMBIGUOUS", Severity.ERROR, "concept_relationship", str(cid),
                f"Host concept {cid} has multiple layer replacements {sorted(matches)}.",
            ))
            continue
        replacement = next(iter(matches))
        replacements[cid] = replacement
        findings.append(Finding(
            "HOST_CONCEPT_SUPERSEDED", Severity.INFO, "concept", str(cid),
            f"Host concept {cid} will be retired in the profile and replaced by {replacement}.",
        ))
    return replacements, tuple(findings)
