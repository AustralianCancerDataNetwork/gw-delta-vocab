"""The contract every release-layout adapter implements."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from gw_delta_vocab.model import DeltaBundle


class LayoutNotRecognised(ValueError):
    """No adapter recognises the folder's layout."""


class DeltaSourceAdapter(Protocol):
    """Reads one release layout into a :class:`DeltaBundle`.

    ``load`` never raises for problems in the release's content: it records them
    as findings on ``bundle.source`` so validation can report everything at once.
    """

    layout: str

    def detect(self, path: Path) -> bool: ...

    def load(self, path: Path) -> DeltaBundle: ...
