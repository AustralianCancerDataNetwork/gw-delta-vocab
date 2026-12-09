"""Point a serving stack config at a built profile (03 TR-1.6, TR-16)."""

import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from oa_configurator import ResolvedCDMDatabase, StackConfig

from gw_delta_vocab.composition import maintenance
from gw_delta_vocab.composition.classification import MAPPING_FILE, ClassificationFiles
from gw_delta_vocab.composition.plan import ProfileTarget


@dataclass(frozen=True)
class SwapResult:
    serve_path: Path
    changed: bool


def check_serve_path(serve: Path, build: Path | None) -> None:
    if build is None:
        raise ValueError("M5-SERVE-CONFIG: serve_config needs a stack config loaded from a file.")
    if serve.resolve() == build.resolve():
        raise ValueError("M5-SERVE-CONFIG: serve_config must not be the stack config compose reads.")
    if serve.parent.resolve() != build.parent.resolve():
        # Relative paths in the copy must resolve exactly as they do in the original.
        raise ValueError("M5-SERVE-CONFIG: serve_config must sit beside the stack config.")
    if serve.is_symlink():
        raise ValueError("M5-SERVE-CONFIG: serve_config cannot be a symbolic link.")


def swap(
    stack: StackConfig, database: ResolvedCDMDatabase, target: ProfileTarget,
    classification: ClassificationFiles, serve: Path,
) -> SwapResult:
    """Write ``serve`` with the CDM entry routed to ``target``, after readiness passes.

    The candidate sits beside ``serve`` so relative paths resolve the same. It is
    verified in a fresh process before ``serve`` is replaced; the previous file is
    kept at ``<serve>.bak``.
    """
    check_serve_path(serve, stack.loaded_path)
    candidate = serve.with_name(f".{serve.stem}.candidate{serve.suffix}")
    candidate.unlink(missing_ok=True)
    try:
        maintenance.derived_config(
            stack, database, target.path, candidate, connection=f"gwdv_profile_{target.profile}"
        )
        if serve.is_file() and serve.read_bytes() == candidate.read_bytes():
            return SwapResult(serve, changed=False)
        with TemporaryDirectory(prefix=".gwdv-swap-") as temporary:
            mapping = Path(temporary) / MAPPING_FILE
            mapping.write_bytes(classification.mapping)
            maintenance.verify(candidate, target, target.lock_path, mapping)
        if serve.exists():
            # Copy, so ``serve`` stays in place until the atomic replace below.
            shutil.copy2(serve, serve.with_name(f"{serve.name}.bak"))
        candidate.replace(serve)
    finally:
        candidate.unlink(missing_ok=True)
    return SwapResult(serve, changed=True)
