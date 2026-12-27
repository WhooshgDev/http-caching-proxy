"""Run a live demo with real processes and save the output with timestamps.

    uv run python demo/run_demo.py

Starts origin.py and proxy.py, sends requests with Windows' own curl.exe and
writes demo/capture.json. render_video.ps1 turns that file into a video.
"""

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PYTHON = getattr(sys, "_base_executable", sys.executable)
CURL = r"C:\Windows\System32\curl.exe"
PROXY = "http://127.0.0.1:8080"
ORIGIN = "http://127.0.0.1:9000"

events, failures = [], []
started = time.perf_counter()


def emit(pane, text):
    events.append({"t": round(time.perf_counter() - started, 3), "pane": pane, "text": text})
    print(f"[{pane}] {text}", flush=True)


def launch(pane, *args):
    emit(pane, "> python " + " ".join(args))
    process = subprocess.Popen([PYTHON, *args], cwd=HERE.parent, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def pump():
        for line in process.stdout:
            emit(pane, line.rstrip())
    threading.Thread(target=pump, daemon=True).start()
    return process


def curl(title, expected, url, *options):
    emit("title", title)
    time.sleep(1.5)
    options = list(options) or ["-i"]
    args = ["-s", *options, "-w", r"\ntime: %{time_total} s\n", "-x", PROXY, url]
    emit("client", f"> curl.exe -s {' '.join(options)} -x {PROXY} {url}")
    result = subprocess.run([CURL, *args], capture_output=True, text=True, timeout=30)
    for line in result.stdout.splitlines():
        if line.strip():
            emit("client", line.rstrip())
    emit("client", "")
    found = re.search(r"^X-Cache: (\S+)", result.stdout, re.M)
    actual = found.group(1) if found else f"no X-Cache, curl exit {result.returncode}"
    if expected == "TUNNEL":
        ok = result.returncode == 0 and "200 Connection Established" in result.stdout and not found
    else:
        ok = actual == expected
    if not ok:
        failures.append(f"{title}: expected {expected}, got {actual}")
    time.sleep(2.5)


def wait(seconds, why):
    for left in range(seconds, 0, -1):
        emit("title", f"{why} ({left} s)")
        time.sleep(1)


origin = proxy = None
try:
    emit("title", "Starting the origin server and the proxy")
    origin = launch("origin", "origin.py", "--delay", "0.3")
    proxy = launch("proxy", "proxy.py")
    time.sleep(2)
    if origin.poll() is not None or proxy.poll() is not None:
        sys.exit("a server did not start; is port 8080 or 9000 in use?")

    curl("1. First request: MISS, fetched from the origin", "MISS", f"{ORIGIN}/static")
    curl("2. Same request again: HIT, the origin is not contacted", "HIT", f"{ORIGIN}/static")
    wait(8, "Waiting for max-age=10 to expire")
    curl("3. Expired: the origin answers 304, REVALIDATED", "REVALIDATED", f"{ORIGIN}/static")
    curl("4. Cache-Control: no-store, first request", "MISS", f"{ORIGIN}/no-store")
    curl("5. no-store again: still MISS, it was never stored", "MISS", f"{ORIGIN}/no-store")
    headers_only = ("-D", "-", "-o", "NUL")
    curl("6. Real website over HTTP: MISS", "MISS", "http://example.com/", *headers_only)
    curl("7. Real website again: HIT", "HIT", "http://example.com/", *headers_only)
    curl("8. Real website over HTTPS: encrypted tunnel, no caching", "TUNNEL",
         "https://example.com/", *headers_only)
    origin.terminate()
    origin.wait()
    emit("origin", "[origin server stopped]")
    wait(3, "The origin server is now stopped")
    curl("9. Origin down: the expired copy is served as STALE", "STALE", f"{ORIGIN}/static")
    emit("title", "Finished: " + ("all 9 steps gave the expected result" if not failures
                                  else f"{len(failures)} of 9 steps were unexpected"))
finally:
    for process in (origin, proxy):
        if process and process.poll() is None:
            process.terminate()

(HERE / "capture.json").write_text(json.dumps(events, indent=1), encoding="utf-8")
print("\nUNEXPECTED:\n" + "\n".join(failures) if failures else "\nAll steps as expected.")
sys.exit(bool(failures))
