"""Live demo for the presentation: press Enter to run each step.

Start the two servers first, each in its own terminal. Delete the folder .cache
before you start the proxy, or it still has the copies from the last time:
    uv run python origin.py --delay 0.3
    uv run python proxy.py
Then:
    uv run python demo/live_demo.py
"""

import os
import re
import subprocess
import sys
import time

CURL = r"C:\Windows\System32\curl.exe"
PROXY = "http://127.0.0.1:8080"
PAGE = "http://127.0.0.1:9000/static"
COLOURS = {"HIT": "92", "MISS": "93", "REVALIDATED": "96", "STALE": "95", "BYPASS": "37"}
SHOWN = ("HTTP/", "Cache-Control", "ETag", "Age", "X-Cache")
MAX_AGE = 10  # so long the page stays fresh, set in origin.py


def curl(*options, url=PAGE):
    """Run curl, show the interesting lines and return (outcome, output)."""
    print(f"\n> curl.exe -i {' '.join(options)}{' ' if options else ''}-x {PROXY} {url}")
    result = subprocess.run(
        [CURL, "-s", "-i", *options, "-w", r"\ntime: %{time_total} s", "-x", PROXY, url],
        capture_output=True, text=True, timeout=30)
    if result.returncode:
        print(f"  curl failed (exit {result.returncode}). Is proxy.py running?")
        return None, ""
    head, _, body = result.stdout.partition("\n\n")
    outcome = None
    for line in head.splitlines():
        if line.startswith("X-Cache"):
            outcome = line.split(": ")[1]
            print(f"  \033[1;{COLOURS.get(outcome, '37')}m{line}\033[0m")
        elif line.startswith(SHOWN):
            print(f"  {line}")
    for line in body.strip().splitlines():
        print(f"  {line}")
    return outcome, result.stdout


def step(title):
    input("\n[Enter] ")
    print(f"\n\033[1m=== {title} ===\033[0m")


def check(outcome, expected):
    if outcome != expected:
        print(f"  (expected {expected})")
        problems.append(f"expected {expected}, got {outcome}")


def wait_until_expired(since):
    while (left := MAX_AGE + 1 - (time.time() - since)) > 0:
        print(f"\r  {left:3.0f} s until the copy is too old ", end="", flush=True)
        time.sleep(0.25)
    print("\r  the copy is too old now            ")


os.system("")  # turns on colours in older Windows consoles
problems = []
print("The page stays fresh for 10 seconds. The server waits 0.3 seconds.")

step("1. First request")
outcome, _ = curl()
if outcome is None:
    sys.exit(1)
stored = time.time()
if outcome != "MISS":
    print("  The proxy still had a copy. Stop proxy.py, delete the folder .cache and start it again.")
check(outcome, "MISS")

step("2. Same request again")
outcome, _ = curl()
if outcome == "REVALIDATED":
    print("  The 10 seconds were over. Asking once more:")
    stored = time.time()
    outcome, _ = curl()
check(outcome, "HIT")

step("3. Ask again after 10 seconds")
wait_until_expired(stored)
check(curl()[0], "REVALIDATED")

step("4. Change the page with a POST, then ask again")
curl("-d", "new")
outcome, output = curl()
stored = time.time()
check(outcome, "MISS")
if not re.search(r"version [2-9]", output):
    problems.append("the page version did not change")

step("5. Stop the server (Ctrl+C in its window), then press Enter")
input("  Stopped? [Enter] ")
wait_until_expired(stored)
check(curl()[0], "STALE")

print("\n" + ("All five steps gave the expected answer." if not problems
              else "Different from expected: " + "; ".join(problems)))
