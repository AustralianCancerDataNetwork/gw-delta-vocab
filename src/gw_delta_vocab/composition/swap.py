"""Point a serving stack config at a verified profile."""

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from groundworkers.plugins import GroundworkersError
from oa_configurator import StackConfig

from gw_delta_vocab.composition import maintenance
from gw_delta_vocab.composition.classification import MAPPING_FILE, ClassificationFiles
from gw_delta_vocab.composition.plan import ProfileTarget
from gw_delta_vocab.serving import MARKER, served_hash


@dataclass(frozen=True)
class SwapResult:
    serve_path: Path
    changed: bool


def check_serve_path(serve: Path, build: Path | None) -> None:
    if build is None or serve.resolve() == build.resolve() or serve.parent.resolve() != build.parent.resolve():
        raise GroundworkersError(
            "INVALID_INPUT", "serve_config must be a separate file beside the build config.",
            target=str(serve),
        )
    if serve.is_symlink() or (serve.exists() and served_hash(serve) is None):
        raise GroundworkersError(
            "INVALID_INPUT", "serve_config already exists without a generated profile marker.",
            target=str(serve), hint="Choose a new file for serve_config.",
        )


def swap(
    stack: StackConfig, routing: maintenance.ProfileRouting, target: ProfileTarget,
    classification: ClassificationFiles, serve: Path,
) -> SwapResult:
    """Write ``serve`` with the CDM entry routed to ``target``, after readiness passes.

    The candidate sits beside ``serve`` so relative paths resolve the same. It is
    verified in a fresh process before ``serve`` is replaced; the previous file is
    kept at ``<serve>.bak``.
    """
    check_serve_path(serve, stack.loaded_path)
    from tempfile import mkstemp

    fd, name = mkstemp(dir=serve.parent, prefix=".gwdv-serve-", suffix=".toml")
    os.close(fd)
    candidate = Path(name)
    try:
        maintenance.derived_config(stack, routing, target, candidate, serving=True)
        with candidate.open("r+b") as stream:
            content = stream.read()
            stream.seek(0)
            content_hash = hashlib.sha256(content).hexdigest()
            stream.write(f"{MARKER}{target.profile_hash} {content_hash}\n".encode() + content)
            stream.flush()
            os.fsync(stream.fileno())
        if serve.is_file() and serve.read_bytes() == candidate.read_bytes():
            return SwapResult(serve, changed=False)
        with TemporaryDirectory(prefix=".gwdv-swap-") as temporary:
            mapping = Path(temporary) / MAPPING_FILE
            mapping.write_bytes(classification.mapping)
            maintenance.verify(candidate, target, target.lock_path, mapping)
        if serve.exists():
            # Copy, so ``serve`` stays in place until the atomic replace below.
            with TemporaryDirectory(dir=serve.parent, prefix=".gwdv-backup-") as backup_dir:
                backup = Path(backup_dir) / "backup.toml"
                shutil.copy2(serve, backup)
                backup.replace(serve.with_name(f"{serve.name}.bak"))
        check_serve_path(serve, stack.loaded_path)
        candidate.replace(serve)
        if hasattr(os, "O_DIRECTORY"):
            fd = os.open(serve.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        candidate.unlink(missing_ok=True)
        candidate.with_name(candidate.name + '.bak').unlink(missing_ok=True)
        candidate.with_name(candidate.name + '.lock').unlink(missing_ok=True)
    return SwapResult(serve, changed=True)
