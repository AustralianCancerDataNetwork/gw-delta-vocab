"""Resolve plugin directory paths against the active stack config file."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_descriptors_dir(
    configured: str | None, config_path: Path | None = None
) -> Path | None:
    return resolve_stack_directory(configured, config_path, "descriptor directory")


def resolve_stack_directory(
    configured: str | None, config_path: Path | None, setting: str
) -> Path | None:
    """Resolve a relative directory against its stack configuration."""
    if configured is None:
        return None
    if not configured.strip():
        raise ValueError(f"The configured {setting} is empty.")

    candidate = Path(configured).expanduser()
    if candidate.is_absolute():
        return candidate

    active_path = os.environ.get("OA_CONFIG_PATH")
    if config_path is None and active_path:
        config_path = Path(active_path).expanduser()
    base = config_path.parent if config_path is not None else Path.cwd()
    return (base / candidate).resolve()
