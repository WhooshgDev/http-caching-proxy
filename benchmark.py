"""The three experiments for the report.

    uv run python benchmark.py      writes results/*.csv
    uv run python charts.py         draws the charts from those files

1. Response time for each way the proxy can answer.
2. Cache size against hit rate.
3. Measured average delay against the prediction from the hit rate.

Experiments 1 and 3 use real TCP connections on this computer, one request at
a time. The origin waits 50 ms per request to stand in for a distant server.
Experiment 2 is a simulation: it runs the real cache and policy code, but the
network is replaced by a function, because only the hit rate matters.
"""

import csv
import random
import socket
import statistics
import time
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import policy
from cache import Cache
from http_message import Headers, Request, Response, read_response
from origin import Origin
from proxy import ProxyServer

RESULTS = Path(__file__).resolve().parent / "results"
ORIGIN_DELAY = 0.05
BODY_SIZE = 10_000

SAMPLES = 80                                    # experiment 1, per case
SHARES = [0.02, 0.05, 0.1, 0.2, 0.3, 0.4, 0.6, 0.8, 1.0]  # experiment 2
SEEDS = range(5)
ZIPF = 0.8     # Zipf-like, as in proxy traces; the exponent varies (Breslau et al., 1999)
OBJECTS = 200
HIT_TARGETS = [0, 0.2, 0.4, 0.6, 0.8, 1.0]      # experiment 3
REQUESTS_PER_TARGET = 150


# --- calculations -----------------------------------------------------------

def popularity(count, exponent):
    """Zipf: page number k gets a share proportional to 1 / k^exponent."""
    raw = [1 / rank ** exponent for rank in range(1, count + 1)]
    return [value / sum(raw) for value in raw]


def predicted_delay(hit_rate, hit_time, miss_time):
    """Average delay = h * T_hit + (1 - h) * T_miss (Kurose & Ross, 2.2.5)."""
    return hit_rate * hit_time + (1 - hit_rate) * miss_time


def summarise(values):
    values = list(values)
    return {"n": len(values), "mean": statistics.fmean(values),
            "median": statistics.median(values),
            "p95": statistics.quantiles(values, n=20, method="inclusive")[-1]}


# --- real requests (experiments 1 and 3) --------------------------------------

def timed_get(port, target, expected):
    """One GET on a new connection. Returns milliseconds until fully read."""
    data = f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode()
    started = time.perf_counter()
    # Connect first, set the timeout afterwards: on Windows, connecting with a
    # timeout can wait for the next 15 ms timer tick and would hide the hit time.
    with socket.create_connection(("127.0.0.1", port)) as connection:
        connection.settimeout(10)
        connection.sendall(data)
        with connection.makefile("rb") as stream:
            response = read_response(stream, "GET")
    elapsed = (time.perf_counter() - started) * 1000
    outcome = response.headers.get("X-Cache")
    if (response.status, outcome, len(response.body)) != (200, expected, BODY_SIZE):
        raise RuntimeError(f"{target}: expected {expected}, got {response.status} {outcome}")
    return elapsed


def response_times(origin, cached, plain):
    """Experiment 1. The cases take turns, so a slow moment affects them all."""
    base = f"http://127.0.0.1:{origin.port}"
    query = f"?size={BODY_SIZE}&max_age=3600"
    timed_get(cached.port, f"{base}/obj/hot{query}", "MISS")
    timed_get(cached.port, f"{base}/no-cache{query}", "MISS")
    cases = {
        "Direct, no proxy": (None, lambda i: (origin.port, f"/obj/d{i}{query}", None)),
        "Proxy, cache off": (plain, lambda i: (plain.port, f"{base}/obj/p{i}{query}", "BYPASS")),
        "MISS": (cached, lambda i: (cached.port, f"{base}/obj/m{i}{query}", "MISS")),
        "REVALIDATED": (cached, lambda i: (cached.port, f"{base}/no-cache{query}", "REVALIDATED")),
        "HIT": (cached, lambda i: (cached.port, f"{base}/obj/hot{query}", "HIT")),
    }
    times = {name: [] for name in cases}
    origin_bytes = dict.fromkeys(cases, 0)
    for i in range(SAMPLES):
        for name, (proxy, make) in cases.items():
            before = proxy.stats["bytes_from_origin"] if proxy else 0
            times[name].append(timed_get(*make(i)))
            after = proxy.stats["bytes_from_origin"] if proxy else BODY_SIZE
            origin_bytes[name] += after - before
    return [{"case": name, **summarise(values),
             "origin_body_bytes_per_request": origin_bytes[name] / SAMPLES}
            for name, values in times.items()]


def average_delay(origin, cached, hit_time, miss_time):
    """Experiment 3. Mix a cached page and new pages to reach a hit rate."""
    base = f"http://127.0.0.1:{origin.port}"
    query = f"?size={BODY_SIZE}&max_age=3600"
    rng = random.Random(1)
    rows = []
    for target in HIT_TARGETS:
        hits, times = 0, []
        for i in range(REQUESTS_PER_TARGET):
            hit = rng.random() < target
            page = "hot" if hit else f"x{target}-{i}"
            times.append(timed_get(cached.port, f"{base}/obj/{page}{query}",
                                   "HIT" if hit else "MISS"))
            hits += hit
        rate = hits / len(times)
        measured = statistics.fmean(times)
        predicted = predicted_delay(rate, hit_time, miss_time)
        rows.append({"hit_rate": rate, "n": len(times), "measured_ms": measured,
                     "predicted_ms": predicted,
                     "error_percent": 100 * (measured - predicted) / predicted})
    return rows


# --- simulation (experiment 2) ------------------------------------------------

def simulate_hit_rate(share, exponent, seed, requests=10_000, objects=OBJECTS):
    """Hit rate when `share` of all pages fits in the cache."""
    proxy = ProxyServer(port=0, cache=Cache(), clock=lambda: 1_800_000_000)
    proxy.close()  # no connections are needed

    def fetch(origin, request):
        return Response(200, "OK", Headers([
            ("Date", policy.http_date(1_800_000_000)), ("Cache-Control", "max-age=3600")]),
            b"x" * 1000)
    proxy._fetch = fetch

    def ask(page):
        request = Request("GET", f"http://site/{page:04d}", "HTTP/1.1", Headers())
        return proxy.handle(request)[1] == "HIT"

    # Load every page once: this measures the space that all of them need,
    # and starts the measurement with a full cache.
    cache = proxy.cache
    ask(0)
    cache.max_bytes = round(share * objects) * cache.used_bytes
    for page in range(1, objects):
        ask(page)
    rng = random.Random(seed)
    pages = rng.choices(range(objects), popularity(objects, exponent), k=requests + 2000)
    for page in pages[:2000]:  # warm-up, not counted
        ask(page)
    return sum(ask(page) for page in pages[2000:]) / requests


def hit_rates():
    jobs = [(share, exponent, seed) for exponent in (ZIPF, 0) for share in SHARES for seed in SEEDS]
    with ProcessPoolExecutor(max_workers=8) as pool:
        rates = list(pool.map(simulate_hit_rate, *zip(*jobs)))
    rows = []
    for exponent in (ZIPF, 0):
        for share in SHARES:
            mine = [r for (s, e, _), r in zip(jobs, rates) if (s, e) == (share, exponent)]
            rows.append({"zipf_exponent": exponent, "cache_share": share, "runs": len(mine),
                         "hit_rate": statistics.fmean(mine),
                         "lowest": min(mine), "highest": max(mine)})
    return rows


def save(name, rows):
    RESULTS.mkdir(exist_ok=True)
    with open(RESULTS / name, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, rows[0].keys())
        writer.writeheader()
        writer.writerows({k: round(v, 4) if isinstance(v, float) else v
                          for k, v in row.items()} for row in rows)
    print(f"\n{name}")
    for row in rows:
        print("  " + "  ".join(f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}"
                               for k, v in row.items()))


def main():
    # The timing experiments run alone, so nothing else disturbs them.
    with tempfile.TemporaryDirectory() as cache_dir:
        origin = Origin(port=0, delay=ORIGIN_DELAY).start()
        cached = ProxyServer(port=0, cache=Cache(cache_dir=cache_dir)).start()
        plain = ProxyServer(port=0, cache=None).start()
        first = response_times(origin, cached, plain)
        save("1_response_time.csv", first)
        means = {row["case"]: row["mean"] for row in first}
        save("3_average_delay.csv", average_delay(origin, cached, means["HIT"], means["MISS"]))
        for server in (cached, plain):
            server.close()
        origin.shutdown()
    save("2_hit_rate.csv", hit_rates())


if __name__ == "__main__":
    main()
