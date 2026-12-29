# HTTP caching proxy

A shared web cache built on raw TCP sockets, using only the Python standard
library. It follows the main rules of RFC 9111 (HTTP Caching).

```
Browser / curl  ->  Proxy (:8080)  ->  Origin server (:9000)
                       |
                  Cache (LRU)
```

## Files

| File | Purpose |
|---|---|
| `proxy.py` | Connections, threads, forwarding, the caching decision |
| `http_message.py` | Parses and writes HTTP messages, including chunked bodies |
| `policy.py` | RFC 9111 rules as pure functions |
| `cache.py` | Storage with a byte limit and LRU eviction |
| `origin.py` | Test server; each path shows one caching situation |
| `benchmark.py` | Runs the three experiments, writes `results/*.csv` |
| `charts.py` | Draws the charts from those files |
| `demo/live_demo.py` | Client for the live demo, five steps |
| `tests/` | Unit tests and end-to-end tests |

## Run

You need [uv](https://docs.astral.sh/uv/). Use two PowerShell terminals:

```powershell
uv run python origin.py --delay 0.3
```

```powershell
uv run python proxy.py
```

The proxy keeps its copies in the folder `.cache` and loads them at the next
start. For an empty cache, delete that folder before you start the proxy.
`--cache-dir=name` uses another folder, and `--cache-dir=""` keeps the copies
in memory only.

In a third terminal, repeat this command and watch `X-Cache`:

```powershell
curl.exe -i -x http://127.0.0.1:8080 http://127.0.0.1:9000/static
```

1. First request: `MISS`.
2. Again within 10 seconds: `HIT`.
3. After 10 seconds: `REVALIDATED` (the origin answers 304).
4. Stop the origin, wait 10 seconds, ask again: `STALE`.

Other paths: `/no-store`, `/private`, `/no-cache`, `/must-revalidate`,
`/shared`, `/expires`, `/heuristic`, `/vary`, `/chunked`, `/cookie`,
`/obj/1?size=1000&delay=0.2&max_age=60`. A POST changes a page and removes it
from the cache:

```powershell
curl.exe -i -x http://127.0.0.1:8080 -d x http://127.0.0.1:9000/static
```

Use `127.0.0.1`, not `localhost`: Windows may try IPv6 first, which adds a
delay and distorts measurements.

## Demo

Start the origin and the proxy as above, with an empty cache. Then run this in
a third terminal and press Enter for each step (Windows only):

```powershell
uv run python demo/live_demo.py
```

It shows `MISS`, `HIT`, `REVALIDATED`, a changed page and `STALE`, and checks
that `X-Cache` is right.

## Tests

```powershell
uv run python -m unittest -v
```

## Experiments

```powershell
uv run python benchmark.py
```

```powershell
uv run python charts.py
```

The first command takes about 50 seconds. Leave the computer idle meanwhile.

1. **Response time:** 80 requests per case over real TCP, 10 KB page. The cases
   take turns, so a slow moment affects all of them.
2. **Cache size and hit rate:** a simulation. It runs the real cache and policy
   code, but no network. Page popularity follows a Zipf distribution, exponent
   0.8, compared with equally popular pages.
3. **Average delay:** 150 requests per hit rate, compared with
   `h * T_hit + (1 - h) * T_miss`, using the times from experiment 1.

What they do not show: client, proxy and origin share one computer, and a fixed
50 ms wait at the origin stands in for network distance. Requests are sent one
at a time, so queueing on a busy access link (Kurose & Ross, 2.2.5) is not
measured.

On Windows, Python's `connect()` with a timeout can wait for the next 15 ms
timer tick. `connect()` in `proxy.py` avoids this; without it, many requests to
the origin took up to about 20 ms longer.

## Where the RFC rules are

| RFC 9111 | Rule | Function in `policy.py` |
|---|---|---|
| 3 | May it be stored? | `is_storable` |
| 4.1 | `Vary` | `vary_names`, `vary_values` |
| 4.2.1, 4.2.2 | Freshness lifetime, heuristic | `freshness_lifetime` |
| 4.2.3 | Age | `current_age` |
| 4.2.4 | Serving stale | `stale_forbidden` |
| 4.3 | Validation, 304 | `validators`, `confirms`, `client_copy_is_current` |
| 4.4 | Invalidation | `invalidates` |

## Limits

- HTTPS goes through a `CONNECT` tunnel (port 443 only). It is encrypted, so it
  is never cached.
- One request per connection; no persistent connections.
- A whole body is held in memory, up to 64 MB.
- With `--cache-dir=""` the cache is in memory only and is lost on exit.
- Partial content (`Range`) is forwarded but not cached.
- Simultaneous misses for one URL each go to the origin.
