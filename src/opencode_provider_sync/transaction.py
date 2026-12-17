"""Safe atomic file replacement with conflict detection and Windows retries."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .errors import TransactionConflictError, TransactionError

_WINDOWS_RETRY_WINERRORS = {5, 32, 33}  # access denied, sharing violation, lock violation
_RETRY_ERRNOS = {errno.EACCES, errno.EPERM, errno.EBUSY}


@dataclass(frozen=True)
class FileSnapshot:
    path: Path
    exists: bool
    data: bytes
    sha256: str
    size: int
    mtime_ns: int | None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def take_snapshot(path: str | os.PathLike[str]) -> FileSnapshot:
    p = Path(path)
    try:
        exists = p.exists()
    except OSError as exc:
        raise TransactionError(f"Cannot inspect {p}: {exc}") from None
    if not exists:
        return FileSnapshot(p, False, b"", sha256_bytes(b""), 0, None)
    try:
        data = p.read_bytes()
        st = p.stat()
    except OSError as exc:
        raise TransactionError(f"Cannot read {p}: {exc}") from None
    return FileSnapshot(
        path=p,
        exists=True,
        data=data,
        sha256=sha256_bytes(data),
        size=len(data),
        mtime_ns=getattr(st, "st_mtime_ns", None),
    )


def ensure_unchanged(path: str | os.PathLike[str], expected: FileSnapshot) -> None:
    current = take_snapshot(path)
    if current.exists != expected.exists or (current.exists and current.sha256 != expected.sha256):
        raise TransactionConflictError(
            f"Configuration {Path(path)} was modified by another process during the update; "
            "aborting without writing"
        )


def _replace_with_retries(
    source: str,
    destination: str,
    *,
    expected: FileSnapshot | None,
    retries: int,
    retry_delay: float,
    sleep: Callable[[float], None],
    before_replace: Callable[[], None] | None = None,
    on_replaced: Callable[[], None] | None = None,
) -> None:
    attempts = max(1, retries)
    for attempt in range(attempts):
        if before_replace is not None:
            before_replace()
        if expected is not None:
            ensure_unchanged(destination, expected)
        try:
            os.replace(source, destination)
            if on_replaced is not None:
                on_replaced()
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            retryable = exc.errno in _RETRY_ERRNOS or winerror in _WINDOWS_RETRY_WINERRORS
            if not retryable or attempt >= attempts - 1:
                raise TransactionError(
                    f"Could not atomically replace {destination}: {exc}"
                ) from None
            sleep(retry_delay * (2**attempt))


def atomic_write_bytes(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    expected: FileSnapshot | None = None,
    retries: int = 5,
    retry_delay: float = 0.15,
    sleep: Callable[[float], None] = time.sleep,
    before_replace: Callable[[], None] | None = None,
    on_replaced: Callable[[], None] | None = None,
) -> None:
    """Atomically write bytes to ``path`` via a temp file in the same directory.

    If ``expected`` is provided the destination must match that snapshot before
    starting and immediately before replacement. On any error the original file
    is left untouched and the temporary file is removed.
    """
    target = Path(path)
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TransactionError(f"Cannot create directory {parent}: {exc}") from None

    if expected is not None:
        ensure_unchanged(target, expected)

    mode: int | None = None
    if os.name != "nt":
        try:
            if target.exists():
                mode = stat.S_IMODE(target.stat().st_mode)
            else:
                mode = 0o600  # configs may contain secrets
        except OSError:
            mode = 0o600

    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                try:
                    os.chmod(tmp_path, mode)
                except OSError:
                    pass
            # Verify temp file content before replacement.
            with open(tmp_path, "rb") as check_handle:
                if check_handle.read() != data:
                    raise TransactionError("Temporary configuration file verification failed")
            if expected is not None:
                ensure_unchanged(target, expected)
            _replace_with_retries(
                tmp_path,
                os.fspath(target),
                expected=expected,
                retries=retries,
                retry_delay=retry_delay,
                sleep=sleep,
                before_replace=before_replace,
                on_replaced=on_replaced,
            )
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        try:
            final = target.read_bytes()
        except OSError as exc:
            raise TransactionError(
                f"Written configuration {target} cannot be read back: {exc}"
            ) from None
        if final != data:
            raise TransactionError(f"Post-write verification failed for {target}")
        if os.name != "nt":
            try:
                dir_fd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except (TransactionError, TransactionConflictError):
        raise
    except OSError as exc:
        raise TransactionError(f"Failed to write configuration {target}: {exc}") from None
