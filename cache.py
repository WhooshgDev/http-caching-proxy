"""Thread-safe in-memory cache with a byte limit and LRU eviction."""

import threading
from collections import OrderedDict
from dataclasses import dataclass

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


class Cache:
    def __init__(self, max_bytes=50 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.used_bytes = 0
        self.evictions = 0
        self._entries = OrderedDict()  # key -> Entry, least recent first
        self._by_url = {}              # url -> set of keys (Vary variants)
        self._lock = threading.Lock()

    def __len__(self):
        return len(self._entries)

    def get(self, url, request_headers):
        """Find the variant matching this request and mark it recently used."""
        with self._lock:
            matches = [
                e for e in (self._entries[k] for k in self._by_url.get(url, ()))
                if policy.vary_values(e.vary, request_headers) == e.vary_values]
            if not matches:
                return None
            entry = max(matches, key=lambda e: e.response_time)
            self._entries.move_to_end(entry.key)
            return entry

    def put(self, entry):
        """Store an entry, evicting the least recently used ones if needed."""
        with self._lock:
            self._remove(entry.key)
            if entry.size > self.max_bytes:
                return False
            while self.used_bytes + entry.size > self.max_bytes:
                self._remove(next(iter(self._entries)))
                self.evictions += 1
            self._entries[entry.key] = entry
            self._by_url.setdefault(entry.url, set()).add(entry.key)
            self.used_bytes += entry.size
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
        entry = self._entries.pop(key, None)
        if entry is None:
            return
        self.used_bytes -= entry.size
        keys = self._by_url[entry.url]
        keys.discard(key)
        if not keys:
            del self._by_url[entry.url]
