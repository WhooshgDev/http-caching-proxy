"""Thread-safe LRU cache with a byte limit, supporting in-memory and on-disk storage."""

import hashlib
import json
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import policy
from http_message import Headers


@dataclass(frozen=True)
class Entry:
    """One stored response. Entries are replaced, never modified."""
    url: str
    status: int
    reason: str
    headers: Headers
    body: bytes
    vary: tuple          # request header names listed in Vary
    vary_values: tuple   # their values in the request that was stored
    request_time: float  # when the proxy sent the request
    response_time: float  # when the proxy received the response

    @property
    def key(self):
        return (self.url, self.vary, self.vary_values)

    @property
    def size(self):
        return len(self.body) + len(self.headers.to_bytes()) + len(self.url)


@dataclass(frozen=True)
class _DiskMeta:
    """In-memory index record for an entry whose body lives on disk."""
    digest: str
    url: str
    status: int
    reason: str
    headers: Headers
    body_size: int
    vary: tuple
    vary_values: tuple
    request_time: float
    response_time: float

    @property
    def key(self):
        return (self.url, self.vary, self.vary_values)

    @property
    def size(self):
        return self.body_size + len(self.headers.to_bytes()) + len(self.url)


def _key_digest(key):
    url, vary, vary_values = key
    raw = json.dumps([url, list(vary), list(vary_values)], ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class Cache:
    def __init__(self, max_bytes=50 * 1024 * 1024, cache_dir=None):
        self.max_bytes = max_bytes
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.used_bytes = 0
        self.evictions = 0
        self._entries = OrderedDict()  # key -> Entry (RAM) or _DiskMeta (disk)
        self._by_url = {}              # url -> set of keys (Vary variants)
        self._lock = threading.Lock()
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._load_disk()

    def __len__(self):
        return len(self._entries)

    def _meta_path(self, digest):
        return self.cache_dir / f"{digest}.meta.json"

    def _body_path(self, digest):
        return self.cache_dir / f"{digest}.body"

    def _load_disk(self):
        """Reload existing on-disk entries in LRU order (oldest mtime first)."""
        for leftover in self.cache_dir.glob("*.tmp"):
            leftover.unlink(missing_ok=True)

        meta_files = sorted(
            self.cache_dir.glob("*.meta.json"),
            key=lambda p: p.stat().st_mtime,
        )
        for meta_path in meta_files:
            digest = meta_path.name.removesuffix(".meta.json")
            body_path = self._body_path(digest)
            try:
                if not body_path.is_file():
                    raise FileNotFoundError(body_path)
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                item = _DiskMeta(
                    digest=digest,
                    url=data["url"],
                    status=int(data["status"]),
                    reason=data["reason"],
                    headers=Headers([tuple(pair) for pair in data["headers"]]),
                    body_size=body_path.stat().st_size,
                    vary=tuple(data["vary"]),
                    vary_values=tuple(data["vary_values"]),
                    request_time=float(data["request_time"]),
                    response_time=float(data["response_time"]),
                )
            except (OSError, KeyError, TypeError, ValueError):
                meta_path.unlink(missing_ok=True)
                body_path.unlink(missing_ok=True)
                continue

            if item.size > self.max_bytes:
                meta_path.unlink(missing_ok=True)
                body_path.unlink(missing_ok=True)
                continue
            self._remove(item.key)
            self._entries[item.key] = item
            self._by_url.setdefault(item.url, set()).add(item.key)
            self.used_bytes += item.size

        while self.used_bytes > self.max_bytes and self._entries:
            self._remove(next(iter(self._entries)))

    def _write_disk(self, entry):
        digest = _key_digest(entry.key)
        body_path = self._body_path(digest)
        meta_path = self._meta_path(digest)
        body_tmp = self.cache_dir / f"{digest}.body.tmp"
        meta_tmp = self.cache_dir / f"{digest}.meta.tmp"

        body_tmp.write_bytes(entry.body)
        os.replace(body_tmp, body_path)

        payload = {
            "url": entry.url,
            "status": entry.status,
            "reason": entry.reason,
            "headers": [list(pair) for pair in entry.headers.items],
            "vary": list(entry.vary),
            "vary_values": list(entry.vary_values),
            "request_time": entry.request_time,
            "response_time": entry.response_time,
        }
        meta_tmp.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
        os.replace(meta_tmp, meta_path)

        return _DiskMeta(
            digest=digest,
            url=entry.url,
            status=entry.status,
            reason=entry.reason,
            headers=entry.headers,
            body_size=len(entry.body),
            vary=entry.vary,
            vary_values=entry.vary_values,
            request_time=entry.request_time,
            response_time=entry.response_time,
        )

    def get(self, url, request_headers):
        """Find the variant matching this request and mark it recently used."""
        with self._lock:
            matches = [
                e for e in (self._entries[k] for k in self._by_url.get(url, ()))
                if policy.vary_values(e.vary, request_headers) == e.vary_values]
            if not matches:
                return None
            item = max(matches, key=lambda e: e.response_time)
            if self.cache_dir is None:
                self._entries.move_to_end(item.key)
                return item
            try:
                body = self._body_path(item.digest).read_bytes()
            except OSError:
                self._remove(item.key)
                return None
            try:
                os.utime(self._meta_path(item.digest), None)
            except OSError:
                pass
            self._entries.move_to_end(item.key)
            return Entry(
                item.url, item.status, item.reason, item.headers, body,
                item.vary, item.vary_values, item.request_time, item.response_time,
            )

    def put(self, entry):
        """Store an entry, evicting the least recently used ones if needed."""
        with self._lock:
            self._remove(entry.key)
            if entry.size > self.max_bytes:
                return False
            while self.used_bytes + entry.size > self.max_bytes:
                self._remove(next(iter(self._entries)))
                self.evictions += 1
            try:
                item = self._write_disk(entry) if self.cache_dir is not None else entry
            except OSError:  # the folder was deleted or the disk is full
                self._delete_files(_key_digest(entry.key))
                return False
            self._entries[entry.key] = item
            self._by_url.setdefault(entry.url, set()).add(entry.key)
            self.used_bytes += item.size
            return True

    def remove(self, entry):
        with self._lock:
            self._remove(entry.key)

    def invalidate(self, url):
        """Drop every variant of a URL."""
        with self._lock:
            for key in list(self._by_url.get(url, ())):
                self._remove(key)

    def _remove(self, key):
        item = self._entries.pop(key, None)
        if item is None:
            return
        self.used_bytes -= item.size
        keys = self._by_url[item.url]
        keys.discard(key)
        if not keys:
            del self._by_url[item.url]
        if self.cache_dir is not None:
            self._meta_path(item.digest).unlink(missing_ok=True)
            self._body_path(item.digest).unlink(missing_ok=True)

    def _delete_files(self, digest):
        """Delete what a failed write left behind, if that is possible."""
        for ending in ("body.tmp", "meta.tmp", "body"):
            try:
                (self.cache_dir / f"{digest}.{ending}").unlink(missing_ok=True)
            except OSError:
                pass
