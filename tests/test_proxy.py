"""End-to-end tests: client socket -> proxy -> origin, over real TCP.

The proxy and the origin share a fake clock, so expiry needs no sleeping.
"""
import shutil
import tempfile
import socket
import threading
import time
import unittest
from unittest import mock

from cache import Cache
from http_message import read_response
from origin import Origin
from proxy import ProxyServer, connect


class Clock:
    def __init__(self):
        self.offset = 0

    def __call__(self):
        return time.time() + self.offset


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.origin = Origin(port=0, clock=self.clock).start()
        self.proxy = ProxyServer(port=0, cache=Cache(), timeout=3, clock=self.clock).start()

    def tearDown(self):
        self.proxy.close()
        self.origin.shutdown()
        self.origin.server_close()

    def raw(self, data, method="GET"):
        with socket.create_connection(("127.0.0.1", self.proxy.port), timeout=10) as s:
            s.sendall(data)
            with s.makefile("rb") as stream:
                return read_response(stream, method)

    def ask(self, path, method="GET", body=b"", port=None, **headers):
        lines = [f"{method} http://127.0.0.1:{port or self.origin.port}{path} HTTP/1.1", "Host: x"]
        lines += [f"{n.replace('_', '-')}: {v}" for n, v in headers.items()]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        response = self.raw("\r\n".join(lines).encode() + b"\r\n\r\n" + body, method)
        response.outcome = response.headers.get("X-Cache")
        return response

    def outcomes(self, path, count=2, **headers):
        return [self.ask(path, **headers).outcome for _ in range(count)]


class Caching(ProxyTest):
    def test_miss_hit_revalidated(self):
        first = self.ask("/static")
        second = self.ask("/static")
        self.clock.offset = 20
        third = self.ask("/static")
        fourth = self.ask("/static")
        self.assertEqual([r.outcome for r in (first, second, third, fourth)],
                         ["MISS", "HIT", "REVALIDATED", "HIT"])
        self.assertEqual({r.body for r in (first, second, third, fourth)},
                         {b"/static version 1\n"})
        self.assertEqual([status for _, _, status in self.origin.requests], [200, 304])
        self.assertNotIn("Age", first.headers)
        self.assertIn("Age", second.headers)

    def test_changed_page_is_fetched_again_after_expiry(self):
        self.ask("/static")
        self.origin.versions["/static"] += 1
        self.assertEqual(self.ask("/static").body, b"/static version 1\n")  # still fresh
        self.clock.offset = 20
        changed = self.ask("/static")
        self.assertEqual((changed.outcome, changed.body), ("MISS", b"/static version 2\n"))

    def test_never_stored(self):
        for path in ("/no-store", "/private", "/cookie"):
            self.assertEqual(self.outcomes(path), ["MISS", "MISS"], path)

    def test_no_cache_always_revalidates(self):
        self.assertEqual(self.outcomes("/no-cache", 3), ["MISS", "REVALIDATED", "REVALIDATED"])

    def test_other_freshness_sources(self):
        for path in ("/shared", "/expires", "/heuristic", "/chunked"):
            self.assertEqual(self.outcomes(path), ["MISS", "HIT"], path)

    def test_revalidation_with_last_modified(self):
        self.ask("/heuristic")
        self.clock.offset = 2 * 24 * 3600
        self.assertEqual(self.ask("/heuristic").outcome, "REVALIDATED")

    def test_vary(self):
        self.assertEqual(self.outcomes("/vary", Accept_Language="en"), ["MISS", "HIT"])
        self.assertEqual(self.outcomes("/vary", Accept_Language="vi"), ["MISS", "HIT"])
        self.assertIn(b"en", self.ask("/vary", Accept_Language="en").body)

    def test_post_invalidates(self):
        self.outcomes("/static")
        self.assertEqual(self.ask("/static", "POST", b"new").outcome, "BYPASS")
        after = self.ask("/static")
        self.assertEqual((after.outcome, after.body), ("MISS", b"/static version 2\n"))

    def test_client_conditional_request(self):
        etag = self.ask("/static").headers.get("ETag")
        answer = self.ask("/static", If_None_Match=etag)
        self.assertEqual((answer.status, answer.outcome, answer.body), (304, "HIT", b""))
        self.assertEqual(self.ask("/static", If_None_Match='"other"').status, 200)

    def test_only_if_cached(self):
        self.assertEqual(self.ask("/static", Cache_Control="only-if-cached").status, 504)
        self.assertEqual(self.origin.requests, [])

    def test_head_uses_cached_get(self):
        full = self.ask("/static")
        head = self.ask("/static", "HEAD")
        self.assertEqual((head.outcome, head.body), ("HIT", b""))
        self.assertEqual(head.headers.get("Content-Length"), str(len(full.body)))

    def test_cache_disabled(self):
        self.proxy.cache = None
        self.assertEqual(self.outcomes("/static"), ["BYPASS", "BYPASS"])

    def test_disk_cache_survives_proxy_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            first_proxy = ProxyServer(port=0, cache=Cache(cache_dir=tmp), timeout=3,
                                      clock=self.clock).start()
            try:
                old_proxy = self.proxy
                self.proxy = first_proxy
                self.assertEqual(self.ask("/static").outcome, "MISS")
            finally:
                first_proxy.close()
                self.proxy = old_proxy

            second_proxy = ProxyServer(port=0, cache=Cache(cache_dir=tmp), timeout=3,
                                       clock=self.clock).start()
            try:
                self.proxy = second_proxy
                reloaded = self.ask("/static")
                self.assertEqual((reloaded.outcome, reloaded.body),
                                 ("HIT", b"/static version 1\n"))
                self.assertEqual(len(self.origin.requests), 1)
            finally:
                second_proxy.close()
                self.proxy = old_proxy


class OriginDown(ProxyTest):
    def stop_origin(self):
        self.origin.shutdown()
        self.origin.server_close()
        self.clock.offset = 20

    def test_stale_copy_is_served(self):
        self.ask("/static")
        self.stop_origin()
        answer = self.ask("/static")
        self.assertEqual((answer.status, answer.outcome), (200, "STALE"))

    def test_must_revalidate_forbids_stale(self):
        self.ask("/must-revalidate")
        self.stop_origin()
        self.assertEqual(self.ask("/must-revalidate").status, 504)

    def test_nothing_cached(self):
        self.stop_origin()
        self.assertEqual(self.ask("/static").status, 502)


class CacheFolderFails(ProxyTest):
    """The proxy can't write to its cache folder. Clients still get every page."""

    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.proxy.cache = Cache(cache_dir=self.folder)
        self.ask("/static")  # stored while the folder still works

    def test_new_page_after_the_folder_was_deleted(self):
        shutil.rmtree(self.folder)
        for _ in range(2):  # nothing is stored, so the second answer is a MISS too
            answer = self.ask("/obj/1")
            self.assertEqual((answer.status, answer.outcome, answer.body),
                             (200, "MISS", b"/obj/1 version 1\n"))

    def test_old_page_after_the_folder_was_deleted(self):
        shutil.rmtree(self.folder)
        self.clock.offset = 20
        answer = self.ask("/static")
        self.assertEqual((answer.status, answer.body), (200, b"/static version 1\n"))

    def test_old_page_when_the_disk_is_full(self):
        # The old copy can still be read, so the proxy asks the origin about it.
        self.clock.offset = 20
        with mock.patch("cache.Path.write_bytes", side_effect=OSError("disk full")):
            answer = self.ask("/static")
        self.assertEqual((answer.status, answer.outcome, answer.body),
                         (200, "REVALIDATED", b"/static version 1\n"))

    def test_old_page_when_files_cannot_be_deleted(self):
        self.clock.offset = 20
        with mock.patch("cache.Path.unlink", side_effect=PermissionError("in use")):
            answer = self.ask("/static")
        self.assertEqual((answer.status, answer.outcome, answer.body),
                         (200, "REVALIDATED", b"/static version 1\n"))

    def test_post_when_files_cannot_be_deleted(self):
        with mock.patch("cache.Path.unlink", side_effect=PermissionError("in use")):
            self.assertEqual(self.ask("/static", "POST", b"new").status, 200)
            after = self.ask("/static")
        self.assertEqual((after.outcome, after.body), ("MISS", b"/static version 2\n"))


class Forwarding(ProxyTest):
    def test_hop_by_hop_headers_are_removed(self):
        self.ask("/static", Connection="X-Secret", X_Secret="1", X_Normal="2",
                 Proxy_Connection="keep-alive")
        seen = self.origin.last_headers
        self.assertEqual((seen["X-Secret"], seen["Proxy-Connection"], seen["X-Normal"]),
                         (None, None, "2"))
        self.assertEqual(seen["Host"], f"127.0.0.1:{self.origin.port}")
        self.assertIn("py-cache-proxy", seen["Via"])

    def test_bad_requests(self):
        for data, status in [
            (b"NONSENSE\r\n\r\n", 400),
            (b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", 400),
            (b"GET http://a/ HTTP/1.1\r\nBad Header: x\r\n\r\n", 400),
            (b"POST http://a/ HTTP/1.1\r\nContent-Length: 1\r\n"
             b"Transfer-Encoding: chunked\r\n\r\n", 400),
            (b"CONNECT a:25 HTTP/1.1\r\n\r\n", 403),
        ]:
            self.assertEqual(self.raw(data).status, status, data)

    def test_loop(self):
        self.assertEqual(self.ask("/", port=self.proxy.port).status, 508)

    def test_slow_origin_gives_504(self):
        self.proxy.timeout = 0.3
        self.assertEqual(self.ask("/static?delay=1").status, 504)

    def test_unreachable_host_respects_the_timeout(self):
        started = time.perf_counter()
        with self.assertRaises(OSError):
            connect("192.0.2.1", 80, 1)  # reserved address that never answers
        self.assertLess(time.perf_counter() - started, 4)

    def test_connect_sets_the_timeout_for_reading(self):
        with connect("127.0.0.1", self.origin.port, 2) as connection:
            self.assertEqual(connection.gettimeout(), 2)

    def test_truncated_response_is_an_error_and_not_cached(self):
        listener = socket.create_server(("127.0.0.1", 0))
        port = listener.getsockname()[1]

        def broken_origin():
            for _ in range(2):
                connection, _ = listener.accept()
                with connection:
                    connection.recv(4096)
                    connection.sendall(b"HTTP/1.1 200 OK\r\nCache-Control: max-age=60\r\n"
                                       b"Content-Length: 100\r\n\r\nonly this")

        thread = threading.Thread(target=broken_origin, daemon=True)
        thread.start()
        self.assertEqual([self.ask("/", port=port).status for _ in range(2)], [502, 502])
        thread.join(5)
        listener.close()

    def test_requests_run_in_parallel(self):
        started = time.perf_counter()
        threads = [threading.Thread(target=self.ask, args=(f"/obj/{n}?delay=0.3",))
                   for n in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLess(time.perf_counter() - started, 1.5)  # 3 s one by one
        self.assertEqual(len(self.origin.requests), 10)


if __name__ == "__main__":
    unittest.main()
