"""HTTP caching proxy built directly on TCP sockets.

    uv run python proxy.py --port 8080

Each client connection gets its own thread, carries one request, and is then
closed. X-Cache in the response says how the proxy answered:

    HIT          fresh copy from the cache, origin not contacted
    MISS         fetched from the origin
    REVALIDATED  stored copy confirmed by the origin with 304 Not Modified
    STALE        expired copy, because the client accepts it or the origin is down
    BYPASS       request type that this proxy never answers from the cache
"""

import argparse
import math
import socket
import sys
import threading
import time
from collections import Counter
from urllib.parse import urlsplit

import policy
from cache import Cache, Entry
from http_message import (
    Headers, HTTPError, Request, Response, read_body, read_request_head, read_response)

PROXY_NAME = "py-cache-proxy"
REASONS = {
    400: "Bad Request", 403: "Forbidden", 413: "Content Too Large",
    431: "Request Header Fields Too Large", 500: "Internal Server Error",
    501: "Not Implemented", 502: "Bad Gateway", 504: "Gateway Timeout",
    508: "Loop Detected",
}
CONDITIONAL = ("If-None-Match", "If-Modified-Since")
# Partial content and unusual preconditions are left to the origin.
BYPASS_HEADERS = ("Range", "If-Range", "If-Match", "If-Unmodified-Since")


def parse_url(target):
    """'http://Host:80/a?b' -> (host, port, path, normalised cache key)"""
    try:
        url = urlsplit(target)
        host, port = url.hostname, url.port or 80
    except ValueError:
        raise HTTPError("bad URL") from None
    if url.scheme.lower() != "http" or not host:
        raise HTTPError("this is a proxy: send an absolute http:// URL")
    path = (url.path or "/") + (f"?{url.query}" if url.query else "")
    name = f"[{host}]" if ":" in host else host
    authority = name if port == 80 else f"{name}:{port}"
    return host, port, path, authority, f"http://{authority}{path}"


def connect(host, port, timeout):
    """Open a TCP connection, giving up after `timeout` seconds.

    Python's own connect timeout can wait for the next 15 ms timer tick on
    Windows, even when the server answers at once. There we let Windows limit
    the attempt instead (TCP_MAXRT, whole seconds) and use a blocking connect.

    With TCP_MAXRT, Windows reports a refused connection as a timeout too. A
    real timeout lasts for the whole limit, so an earlier one is a refusal.
    """
    if sys.platform != "win32":
        return socket.create_connection((host, port), timeout)
    TCP_MAXRT = 5  # from ws2ipdef.h; Python's socket module does not name it
    limit = math.ceil(timeout)
    failure = OSError("no address found")
    for family, kind, protocol, _, address in socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM):
        connection = socket.socket(family, kind, protocol)
        started = time.monotonic()
        try:
            connection.setsockopt(socket.IPPROTO_TCP, TCP_MAXRT, limit)
            connection.connect(address)
            connection.settimeout(timeout)  # for sending and receiving
            return connection
        except OSError as error:
            connection.close()
            failure = error
            if isinstance(error, TimeoutError) and time.monotonic() - started < 0.8 * limit:
                failure = ConnectionRefusedError("connection refused")
    raise failure


def error_response(status, text):
    body = f"{status} {REASONS.get(status, 'Error')}: {text}\n".encode()
    return Response(status, REASONS.get(status, "Error"), Headers([
        ("Content-Type", "text/plain; charset=utf-8"),
        ("Content-Length", str(len(body)))]), body)


class ProxyServer:
    def __init__(self, host="127.0.0.1", port=8080, cache=None, timeout=10,
                 clock=time.time, verbose=False):
        """cache=None turns caching off, for comparison measurements."""
        self.cache = cache
        self.timeout = timeout
        self.clock = clock
        self.verbose = verbose
        self.stats = Counter()
        self._stats_lock = threading.Lock()
        self._running = True
        self._listener = socket.create_server((host, port), backlog=128)
        self._listener.settimeout(0.5)  # so Ctrl+C works on Windows
        self.port = self._listener.getsockname()[1]

    # --- connections ------------------------------------------------------

    def serve_forever(self):
        while self._running:
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break  # listener closed
            threading.Thread(target=self._serve_client, args=(client,), daemon=True).start()

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def close(self):
        self._running = False
        self._listener.close()

    def _serve_client(self, client):
        started = time.perf_counter()
        request, outcome = None, "ERROR"
        with client:
            client.settimeout(self.timeout)
            try:
                with client.makefile("rb") as stream:
                    try:
                        request = read_request_head(stream)
                        if request is None:
                            return
                        if request.method == "CONNECT":
                            self._tunnel(client, stream, request.target)
                            return
                        if "100-continue" in request.headers.get("Expect", "").lower():
                            client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                        request.body = read_body(stream, request.headers, until_close=False)
                        response, outcome = self.handle(request)
                    except HTTPError as error:
                        response = error_response(error.status, error)
                    except TimeoutError:
                        return  # the client was too slow
                    self._finish(response, outcome)
                    client.sendall(response.to_bytes())
                    client.shutdown(socket.SHUT_WR)
            except OSError:
                return  # the client went away
        elapsed = (time.perf_counter() - started) * 1000
        self._count(outcome, len(response.body))
        if self.verbose:
            what = f"{request.method} {request.target}" if request else "(bad request)"
            print(f"{time.strftime('%H:%M:%S')}  {outcome:<11} {response.status}  "
                  f"{elapsed:7.1f} ms  {len(response.body):>8} B  {what}", flush=True)

    def _finish(self, response, outcome):
        response.headers.set("X-Cache", outcome)
        response.headers.add("Via", f"1.1 {PROXY_NAME}")
        response.headers.set("Connection", "close")

    def _count(self, outcome, size):
        with self._stats_lock:
            self.stats[outcome] += 1
            self.stats["bytes_to_clients"] += size

    # --- the caching decision -----------------------------------------------

    def handle(self, request):
        """Answer a request. Returns (response, outcome)."""
        if PROXY_NAME in request.headers.get("Via", ""):
            return error_response(508, "request already passed this proxy"), "ERROR"
        host, port, path, authority, url = parse_url(request.target)
        origin = (host, port, path, authority)

        if (self.cache is None or request.method not in ("GET", "HEAD")
                or any(h in request.headers for h in BYPASS_HEADERS)):
            response = self._fetch_or_error(origin, request)
            if self.cache is not None and policy.invalidates(request.method, response.status):
                self.cache.invalidate(url)
            return response, "BYPASS"

        entry = self.cache.get(url, request.headers)
        if entry:
            outcome = policy.usable_without_origin(entry, request, self.clock())
            if outcome:
                return self._from_cache(entry, request), outcome
        if "only-if-cached" in policy.cache_control(request.headers):
            return error_response(504, "not in cache (only-if-cached)"), "MISS"
        if request.method == "HEAD":
            return self._fetch_or_error(origin, request), "MISS"
        if entry:
            return self._revalidate(origin, url, entry, request)
        return self._fetch_and_store(origin, url, request), "MISS"

    def _from_cache(self, entry, request):
        headers = entry.headers.copy()
        headers.set("Age", max(0, int(policy.current_age(entry, self.clock()))))
        return self._answer(entry, request, headers)

    @staticmethod
    def _answer(entry, request, headers):
        """Send the body, or just 304 if the client already has this version."""
        if entry.status == 200 and policy.client_copy_is_current(request, headers):
            headers.remove("Content-Length", "Content-Type", "Content-Encoding")
            return Response(304, "Not Modified", headers)
        body = b"" if request.method == "HEAD" else entry.body
        return Response(entry.status, entry.reason, headers, body)

    def _fetch_and_store(self, origin, url, request):
        sent = self.clock()
        response = self._fetch_or_error(origin, request)
        self._store(url, request, response, sent)
        return response

    def _store(self, url, request, response, sent):
        """Build an entry and store it if the policy allows. Returns the entry."""
        names = policy.vary_names(response.headers)
        entry = Entry(
            url, response.status, response.reason, response.headers.copy(),
            response.body, names, policy.vary_values(names, request.headers),
            request_time=sent, response_time=self.clock())
        if policy.is_storable(request, response):
            self.cache.put(entry)
        return entry

    def _revalidate(self, origin, url, entry, request):
        """The stored copy may not be used as is: ask the origin about it."""
        # Our validators replace the client's; its own are answered later.
        conditional = Request(request.method, request.target, request.version,
                              request.headers.copy(), request.body)
        conditional.headers.remove(*CONDITIONAL)
        for name, value in policy.validators(entry):
            conditional.headers.add(name, value)

        sent = self.clock()
        try:
            response = self._fetch(origin, conditional)
            if response.status == 304 and not policy.confirms(response, entry):
                self.cache.remove(entry)
                conditional.headers.remove(*CONDITIONAL)
                sent = self.clock()
                response = self._fetch(origin, conditional)
        except (OSError, HTTPError) as error:
            # 4.2.4: a disconnected cache may serve stale unless forbidden.
            asked = policy.cache_control(request.headers)
            if policy.stale_forbidden(entry) or asked.keys() & {"no-cache", "max-age"}:
                return error_response(504, f"cannot revalidate: {error}"), "ERROR"
            return self._from_cache(entry, request), "STALE"

        if response.status == 304:
            response = self._refresh(entry, response)
            if not policy.is_storable(request, response):
                self.cache.remove(entry)
            current = self._store(url, conditional, response, sent)
            return self._from_cache(current, request), "REVALIDATED"
        current = self._store(url, conditional, response, sent)
        return self._answer(current, request, current.headers.copy()), "MISS"

    @staticmethod
    def _refresh(entry, not_modified):
        """Merge the headers of a 304 into the stored response (3.2)."""
        headers = entry.headers.copy()
        headers.remove("Age")
        updates = not_modified.headers.copy()
        updates.remove("Content-Length")
        headers.remove(*(name for name, _ in updates.items))
        headers.items += updates.items
        return Response(entry.status, entry.reason, headers, entry.body)

    # --- talking to the origin ----------------------------------------------

    def _fetch(self, origin, request):
        """Send the request to the origin and read the whole response."""
        host, port, path, authority = origin
        headers = request.headers.without_hop_by_hop()
        headers.remove("Host", "Expect", "Content-Length")
        headers.items.insert(0, ("Host", authority))
        headers.add("Via", f"1.1 {PROXY_NAME}")
        headers.set("Connection", "close")
        if request.body or request.method in ("POST", "PUT", "PATCH"):
            headers.set("Content-Length", len(request.body))
        outgoing = Request(request.method, path, "HTTP/1.1", headers, request.body)

        with connect(host, port, self.timeout) as server:
            server.sendall(outgoing.to_bytes())
            with server.makefile("rb") as stream:
                response = read_response(stream, request.method)
        with self._stats_lock:
            self.stats["origin_requests"] += 1
            self.stats["bytes_from_origin"] += len(response.body)

        response.headers = response.headers.without_hop_by_hop()
        if "Date" not in response.headers:
            response.headers.add("Date", policy.http_date(self.clock()))
        # The body is no longer chunked, so state its length instead.
        if request.method != "HEAD" and response.status not in (204, 304):
            response.headers.set("Content-Length", len(response.body))
        return response

    def _fetch_or_error(self, origin, request):
        try:
            return self._fetch(origin, request)
        except TimeoutError:
            return error_response(504, "the origin did not answer in time")
        except OSError as error:
            return error_response(502, f"cannot reach the origin: {error}")
        except HTTPError as error:
            return error_response(502, f"invalid response from the origin: {error}")

    # --- HTTPS --------------------------------------------------------------

    def _tunnel(self, client, stream, target):
        """CONNECT: copy bytes both ways. They are encrypted: no caching."""
        host, _, port = target.rpartition(":")
        if port != "443" or not host:
            raise HTTPError("CONNECT is allowed to port 443 only", 403)
        try:
            server = connect(host.strip("[]"), 443, self.timeout)
        except OSError as error:
            raise HTTPError(f"cannot reach {host}: {error}", 502) from None
        if self.verbose:
            print(f"{time.strftime('%H:%M:%S')}  TUNNEL      {target}", flush=True)
        self._count("TUNNEL", 0)
        with server:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            client.settimeout(60)
            server.settimeout(60)

            def copy(read, destination):
                try:
                    while data := read(65536):
                        destination.sendall(data)
                    destination.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

            # The stream may already hold bytes that followed the CONNECT.
            upload = threading.Thread(target=copy, args=(stream.read1, server), daemon=True)
            upload.start()
            copy(server.recv, client)
            upload.join()


def main():
    parser = argparse.ArgumentParser(description="HTTP caching proxy")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--cache-mb", type=float, default=50, help="cache size limit")
    parser.add_argument("--cache-dir", default=".cache", help="disk cache directory (empty for RAM)")
    parser.add_argument("--timeout", type=float, default=10, help="seconds")
    parser.add_argument("--no-cache", action="store_true", help="forward only")
    args = parser.parse_args()

    cache_dir = args.cache_dir or None
    cache = None if args.no_cache else Cache(int(args.cache_mb * 1024 * 1024), cache_dir=cache_dir)
    server = ProxyServer(args.host, args.port, cache, args.timeout, verbose=True)
    if cache is None:
        cache_info = "off"
    elif cache_dir:
        cache_info = f"{args.cache_mb:g} MB on disk ({cache_dir}, {len(cache)} loaded)"
    else:
        cache_info = f"{args.cache_mb:g} MB in memory"
    print(f"Proxy on http://{args.host}:{server.port}, cache {cache_info}. Ctrl+C to stop.",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.close()
    print("\nSummary")
    for name, value in sorted(server.stats.items()):
        print(f"  {name:<18}{value}")
    cacheable = sum(server.stats[k] for k in ("HIT", "REVALIDATED", "MISS", "STALE"))
    if cacheable:
        hit_ratio = server.stats["HIT"] / cacheable
        reused_ratio = (server.stats["HIT"] + server.stats["REVALIDATED"]) / cacheable
        print(f"  {'hit_ratio':<18}{hit_ratio:.2%}")
        print(f"  {'reused_ratio':<18}{reused_ratio:.2%} (HIT + REVALIDATED)")


if __name__ == "__main__":
    main()
