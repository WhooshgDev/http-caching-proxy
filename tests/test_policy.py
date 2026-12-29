"""Unit tests for the caching rules. No networking; time is just a number."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import policy
from cache import Cache, Entry
from http_message import Headers, Request, Response

NOW = 1_800_000_000


def req(**headers):
    items = [(n.replace("_", "-"), v) for n, v in headers.items()]
    return Request("GET", "http://a/", "HTTP/1.1", Headers(items))


def entry(url="http://a/", body=b"x", vary=(), values=(), **headers):
    headers.setdefault("Date", policy.http_date(NOW))
    items = [(n.replace("_", "-"), v) for n, v in headers.items()]
    return Entry(url, 200, "OK", Headers(items), body, vary, values, NOW, NOW)


class Storing(unittest.TestCase):
    def storable(self, request=None, status=200, **headers):
        items = [(n.replace("_", "-"), v) for n, v in headers.items()]
        return policy.is_storable(request or req(), Response(status, "", Headers(items)))

    def test_plain_200(self):
        self.assertTrue(self.storable())

    def test_no_store_and_private(self):
        self.assertFalse(self.storable(Cache_Control="no-store"))
        self.assertFalse(self.storable(Cache_Control="max-age=60, Private"))
        self.assertFalse(self.storable(req(Cache_Control="no-store")))

    def test_authorization_needs_permission(self):
        secret = req(Authorization="Basic abc")
        self.assertFalse(self.storable(secret, Cache_Control="max-age=60"))
        self.assertTrue(self.storable(secret, Cache_Control="public, max-age=60"))

    def test_vary_star(self):
        self.assertFalse(self.storable(Vary="*", Cache_Control="max-age=60"))

    def test_status(self):
        self.assertTrue(self.storable(status=404))
        self.assertFalse(self.storable(status=500))
        self.assertTrue(self.storable(status=500, Cache_Control="max-age=5"))
        self.assertFalse(self.storable(status=206, Cache_Control="max-age=5"))

    def test_cookie(self):
        self.assertFalse(self.storable(Set_Cookie="a=b"))
        self.assertTrue(self.storable(Set_Cookie="a=b", Cache_Control="max-age=5"))


class Freshness(unittest.TestCase):
    def lifetime(self, **headers):
        return policy.freshness_lifetime(200, entry(**headers).headers)

    def test_priority(self):
        later = policy.http_date(NOW + 30)
        self.assertEqual(self.lifetime(Cache_Control="max-age=5, s-maxage=9", Expires=later), 9)
        self.assertEqual(self.lifetime(Cache_Control="max-age=5", Expires=later), 5)
        self.assertEqual(self.lifetime(Expires=later), 30)

    def test_invalid_values_mean_stale(self):
        self.assertEqual(self.lifetime(Cache_Control="max-age=abc"), 0)
        self.assertEqual(self.lifetime(Expires="0"), 0)

    def test_heuristic(self):
        self.assertEqual(self.lifetime(Last_Modified=policy.http_date(NOW - 1000)), 100)
        self.assertEqual(self.lifetime(Last_Modified=policy.http_date(0)), 24 * 3600)
        self.assertEqual(self.lifetime(), 0)

    def test_age_counts_time_before_and_after_arrival(self):
        self.assertEqual(policy.current_age(entry(Age="7"), NOW + 3), 10)
        old = entry(Date=policy.http_date(NOW - 20))
        self.assertEqual(policy.current_age(old, NOW + 3), 23)


class Using(unittest.TestCase):
    def use(self, response_cc, after, **request):
        return policy.usable_without_origin(
            entry(Cache_Control=response_cc), req(**request), NOW + after)

    def test_fresh_then_stale(self):
        self.assertEqual(self.use("max-age=10", 9), "HIT")
        self.assertIsNone(self.use("max-age=10", 10))

    def test_no_cache(self):
        self.assertIsNone(self.use("no-cache, max-age=10", 0))
        self.assertIsNone(self.use("max-age=10", 0, Cache_Control="no-cache"))
        self.assertIsNone(self.use("max-age=10", 0, Pragma="no-cache"))

    def test_client_limits(self):
        self.assertIsNone(self.use("max-age=10", 5, Cache_Control="max-age=3"))
        self.assertIsNone(self.use("max-age=10", 5, Cache_Control="min-fresh=8"))

    def test_max_stale(self):
        self.assertEqual(self.use("max-age=10", 15, Cache_Control="max-stale=5"), "STALE")
        self.assertIsNone(self.use("max-age=10", 16, Cache_Control="max-stale=5"))
        self.assertEqual(self.use("max-age=10", 99, Cache_Control="max-stale"), "STALE")
        self.assertIsNone(self.use("max-age=10, must-revalidate", 11, Cache_Control="max-stale"))


class Storage(unittest.TestCase):
    def test_lru_eviction(self):
        one = entry("http://a/1", b"x" * 100)
        cache = Cache(max_bytes=one.size * 2)
        cache.put(one)
        cache.put(entry("http://a/2", b"x" * 100))
        cache.get("http://a/1", Headers())  # now /2 is least recently used
        cache.put(entry("http://a/3", b"x" * 100))
        self.assertIsNotNone(cache.get("http://a/1", Headers()))
        self.assertIsNone(cache.get("http://a/2", Headers()))
        self.assertIsNotNone(cache.get("http://a/3", Headers()))
        self.assertEqual((cache.evictions, cache.used_bytes), (1, one.size * 2))

    def test_replacing_does_not_leak_space(self):
        cache = Cache()
        for _ in range(5):
            cache.put(entry(body=b"x" * 50))
        self.assertEqual((len(cache), cache.used_bytes), (1, entry(body=b"x" * 50).size))

    def test_too_large_is_not_stored(self):
        cache = Cache(max_bytes=10)
        self.assertFalse(cache.put(entry()))
        self.assertEqual(cache.used_bytes, 0)

    def test_variants(self):
        cache = Cache()
        for language in ("en", "vi"):
            cache.put(entry(body=language.encode(), vary=("accept-language",), values=(language,)))
        self.assertEqual(cache.get("http://a/", Headers([("Accept-Language", "vi")])).body, b"vi")
        self.assertIsNone(cache.get("http://a/", Headers([("Accept-Language", "fr")])))
        cache.invalidate("http://a/")
        self.assertEqual((len(cache), cache.used_bytes), (0, 0))

    def test_disk_persistence_and_eviction(self):
        with tempfile.TemporaryDirectory() as tmp:
            one = entry("http://a/1", b"x" * 100)
            cache = Cache(max_bytes=one.size * 2, cache_dir=tmp)
            cache.put(one)
            cache.put(entry("http://a/2", b"y" * 100))
            self.assertEqual(len(list(Path(tmp).glob("*.body"))), 2)

            # Restarting the cache reloads entries from disk.
            reloaded = Cache(max_bytes=one.size * 2, cache_dir=tmp)
            self.assertEqual(len(reloaded), 2)
            self.assertEqual(reloaded.get("http://a/1", Headers()).body, b"x" * 100)

            # Adding a 3rd entry evicts /2 from both index and disk.
            reloaded.put(entry("http://a/3", b"z" * 100))
            self.assertIsNone(reloaded.get("http://a/2", Headers()))
            self.assertEqual(len(list(Path(tmp).glob("*.body"))), 2)

            reloaded.invalidate("http://a/1")
            self.assertEqual(len(list(Path(tmp).glob("*.body"))), 1)
            self.assertEqual(len(list(Path(tmp).glob("*.meta.json"))), 1)

    def test_put_after_the_folder_was_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "cache"
            cache = Cache(cache_dir=folder)
            one = entry("http://a/1")
            self.assertTrue(cache.put(one))
            shutil.rmtree(folder)

            self.assertFalse(cache.put(entry("http://a/2")))
            self.assertEqual((len(cache), cache.used_bytes), (1, one.size))
            self.assertIsNone(cache.get("http://a/2", Headers()))

            self.assertFalse(cache.put(one))  # its old copy no longer counts
            self.assertEqual((len(cache), cache.used_bytes), (0, 0))
            self.assertIsNone(cache.get("http://a/1", Headers()))

    def test_failed_write_leaves_no_files(self):
        for step, results in [
            ("cache.os.replace", [None, OSError("disk full")]),  # leaves both .tmp files
            ("cache.Path.write_text", [OSError("disk full")]),  # leaves the .body file
        ]:
            with self.subTest(step), tempfile.TemporaryDirectory() as tmp:
                cache = Cache(cache_dir=tmp)
                with mock.patch(step, side_effect=results):
                    self.assertFalse(cache.put(entry()))
                self.assertEqual([p.name for p in Path(tmp).iterdir()], [])
                self.assertEqual((len(cache), cache.used_bytes), (0, 0))
                self.assertTrue(cache.put(entry()))  # works again when there is space

    def test_failed_write_when_files_cannot_be_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Cache(cache_dir=tmp)
            with (mock.patch("cache.os.replace", side_effect=OSError("disk full")),
                  mock.patch("cache.Path.unlink", side_effect=PermissionError("in use"))):
                self.assertFalse(cache.put(entry()))
            self.assertEqual((len(cache), cache.used_bytes), (0, 0))


if __name__ == "__main__":
    unittest.main()
