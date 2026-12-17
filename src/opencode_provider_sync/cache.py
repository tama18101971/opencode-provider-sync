"""Local JSON cache for public OpenRouter API responses.

Cache files contain only public API data (no API keys, no user configuration).
Writes are atomic; corrupt entries are ignored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)
CACHE_SCHEMA = 1


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


@dataclass(frozen=True)
class CacheEntry:
    key: str
    data: Any
    fetched_at: float
    age_seconds: float
    fresh: bool


class ApiCache:
    def __init__(
        self,
        directory: Path,
        *,
        ttl_seconds: int,
        enabled: bool = True,
        now_fn: Callable[[], float] = time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.directory = directory
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.enabled = enabled
        self._now = now_fn
        self._log = logger or _LOGGER

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.json"

    def get(self, key: str) -> CacheEntry | None:
        if not self.enabled:
            return None
        path = self._path(key)
        try:
            if not path.is_file():
                return None
            if path.stat().st_size > 20 * 1024 * 1024:
                self._log.warning("Ignoring oversized cache entry %s", path.name)
                return None
            payload = json.loads(
                path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_keys
            )
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            self._log.warning("Ignoring unreadable cache entry %s: %s", path.name, exc)
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("schema") != CACHE_SCHEMA or payload.get("key") != key:
            return None
        fetched_at = payload.get("fetched_at")
        if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
            return None
        if "data" not in payload:
            return None
        now = float(self._now())
        age = now - float(fetched_at)
        # Small negative ages (clock skew) are treated as fresh; large negative ages are not.
        fresh = -60.0 <= age <= float(self.ttl_seconds)
        return CacheEntry(
            key=key,
            data=payload["data"],
            fetched_at=float(fetched_at),
            age_seconds=max(0.0, age),
            fresh=fresh,
        )

    def set(self, key: str, data: Any) -> bool:
        if not self.enabled:
            return False
        payload = {
            "schema": CACHE_SCHEMA,
            "key": key,
            "fetched_at": float(self._now()),
            "data": data,
        }
        tmp_path: str | None = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            fd, tmp_path = tempfile.mkstemp(prefix=".cache-", suffix=".tmp", dir=self.directory)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            os.replace(tmp_path, self._path(key))
            tmp_path = None
            return True
        except OSError as exc:
            self._log.warning("Could not write API cache: %s", exc)
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def stats(self) -> dict[str, Any]:
        if not self.directory.is_dir():
            return {"entries": 0, "fresh": 0, "stale": 0}
        entries = 0
        fresh = 0
        stale = 0
        for path in self.directory.glob("*.json"):
            try:
                payload = json.loads(
                    path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_keys
                )
                fetched_at = float(payload["fetched_at"])
            except Exception:
                continue
            entries += 1
            age = float(self._now()) - fetched_at
            if -60.0 <= age <= float(self.ttl_seconds):
                fresh += 1
            else:
                stale += 1
        return {"entries": entries, "fresh": fresh, "stale": stale}
