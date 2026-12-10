"""Read the generated serve route without starting deployment tools."""

import hashlib
import re
import tomllib
from pathlib import Path

MARKER = "# gw-delta-vocab profile "


def served_hash(path: Path | None) -> str | None:
    """Read the profile hash only when the generated config body matches its marker."""
    if path is None or not path.is_file() or path.is_symlink():
        return None
    with path.open("rb") as stream:
        line = stream.readline(200).decode("ascii", errors="replace").strip()
        if not line.startswith(MARKER):
            return None
        fields = line.removeprefix(MARKER).split()
        if len(fields) != 2 or any(re.fullmatch(r"[a-f0-9]{64}", item) is None for item in fields):
            return None
        digest, expected = fields
        return digest if hashlib.file_digest(stream, "sha256").hexdigest() == expected else None


def serving_database(path: Path) -> Path:
    """Resolve the generated copy's Groundworkers CDM file."""
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    package = config.get("tools", {}).get("groundworkers", {})
    database = config["databases"][package.get("cdm_db", "cdm_db")]
    connection = config["connections"][database["connection"]]
    return (path.parent / connection["database_name"]).resolve()
