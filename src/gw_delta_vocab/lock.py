"""Canonical vocabulary lock owned by gw-delta-vocab."""

import hashlib
import json
from dataclasses import asdict, dataclass

CONTRACT_VERSION = "1.0"


@dataclass(frozen=True)
class HostIdentity:
    vocabulary_version: str
    cdm_file_sha256: str


@dataclass(frozen=True)
class LockedLayer:
    id: str
    version: str
    role: str
    bundle_sha256: str
    descriptor_sha256: str
    ancestry_sha256: str

    @property
    def label(self) -> str:
        return f"{self.id}@{self.version}"


def canonical_json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


@dataclass(frozen=True)
class VocabularyLock:
    profile: str
    profile_hash: str
    host: HostIdentity
    layers: tuple[LockedLayer, ...]
    classification_sha256: str
    contract_version: str = CONTRACT_VERSION

    def to_bytes(self) -> bytes:
        return canonical_json(asdict(self))

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.to_bytes()).hexdigest()
