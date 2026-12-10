"""Shared local file checks used by release intake and composition."""

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from groundworkers.plugins import GroundworkersError


def sha256_file(path: Path) -> str:
    """Stream the content hash of a local file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


type FileStamp = tuple[int, int, int, int, int]


def file_stamp(path: Path) -> FileStamp | None:
    """Identify the ordinary filesystem changes that invalidate a file digest."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=16)
def _cached_hash(path: Path, stamp: FileStamp) -> str:
    digest = sha256_file(path)
    if file_stamp(path) != stamp:
        raise GroundworkersError("BACKEND_UNAVAIL", "File changed while calculating its digest.", target=str(path))
    return digest


def cached_sha256(path: Path, cache_file: Path | None = None) -> str:
    """Reuse the digest while the file identity and timestamps are unchanged."""
    stamp = file_stamp(path)
    if stamp is None:
        raise GroundworkersError("NOT_FOUND", "File does not exist.", target=str(path))
    if cache_file is not None and cache_file.is_file() and not cache_file.is_symlink():
        try:
            record = json.loads(cache_file.read_text(encoding="utf-8"))
            digest = record["sha256"]
            if record["path"] == str(path) and record["stamp"] == list(stamp) and re.fullmatch(r"[a-f0-9]{64}", digest):
                return digest
        except (OSError, TypeError, ValueError, KeyError):
            pass
    return _cached_hash(path, stamp)


def remember_sha256(cache_file: Path, source: Path, digest: str, stamp: FileStamp) -> None:
    """Write the host checksum cache atomically under the profile directory lock."""
    if file_stamp(source) != stamp:
        return
    payload = json.dumps({"path": str(source), "stamp": stamp, "sha256": digest})
    if cache_file.is_file() and not cache_file.is_symlink():
        try:
            if cache_file.read_text(encoding="utf-8") == payload:
                return
        except (OSError, UnicodeError):
            pass
    with NamedTemporaryFile(dir=cache_file.parent, delete=False, mode="w", encoding="utf-8") as stream:
        temporary = Path(stream.name)
        stream.write(payload)
    try:
        temporary.replace(cache_file)
    finally:
        temporary.unlink(missing_ok=True)
