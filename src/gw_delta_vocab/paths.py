"""Resolve plugin paths against the active stack configuration."""

from pathlib import Path

from groundworkers.plugins import GroundworkersError
from oa_configurator import active_config_path


def resolve_stack_directory(configured: str | None, config_path: Path | None, setting: str) -> Path | None:
    """Resolve relative paths beside the loaded or active configuration."""
    if configured is None:
        return None
    if not configured.strip():
        raise GroundworkersError("INVALID_INPUT", "Configured path is empty.", target=setting)
    path = Path(configured).expanduser()
    return path if path.is_absolute() else (config_path or active_config_path()).parent / path
