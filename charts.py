"""Draw the report charts from results/*.csv as SVG, and PNG through Edge.

    uv run python charts.py
"""

import csv
import math
import subprocess
import tempfile
import time
from html import escape
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
WIDTH, HEIGHT = 900, 520
INK, SOFT, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
BLUE, ORANGE = "#257de0", "#f47230"


def text(x, y, content, size=15, colour=SOFT, anchor="start", extra=""):
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{colour}" '
            f'text-anchor="{anchor}" {extra}>{escape(content)}</text>')


def page(title, subtitle, parts):
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        f'viewBox="0 0 {WIDTH} {HEIGHT}" font-family="Segoe UI, system-ui, sans-serif">',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="#ffffff"/>',
        text(30, 42, title, 22, INK, extra='font-weight="600"'),
        text(30, 68, subtitle), *parts, "</svg>"])


def bar_chart(title, subtitle, rows, unit):
    left, right, top, step = 190, 800, 115, 80
    largest = max(value for _, value in rows)
    parts = []
    for i, (name, value) in enumerate(rows):
        y, width = top + i * step, max(2, (right - left) * value / largest)
        r = min(4, width / 2)
        parts.append(text(left - 14, y + 17, name, 16, INK, "end"))
        parts.append(f'<path fill="{BLUE}" d="M{left},{y} h{width - r:.1f} q{r},0 {r},{r} '
                     f'v{24 - 2 * r} q0,{r} -{r},{r} h-{width - r:.1f} z"/>')
        parts.append(text(left + width + 8, y + 17, f"{value:.1f} {unit}", 16, INK))
    bottom = top + len(rows) * step - 26
    parts.append(f'<path d="M{left},{top - 12} V{bottom}" stroke="{AXIS}"/>')
    return page(title, subtitle, parts)


def line_chart(title, subtitle, series, x_name, y_name, x_max, y_max, notes=()):
    """series: (name, colour, [(x, y)], draw line?, draw markers?)"""
    left, right, top, bottom = 80, 860, 130, 450

    def sx(x):
        return left + (right - left) * x / x_max

    def sy(y):
        return bottom - (bottom - top) * y / y_max

    parts, legend_x = [], left
    for name, colour, _, line, marker in series:
        if line:
            parts.append(f'<path d="M{legend_x},98 h24" stroke="{colour}" stroke-width="2"/>')
        if marker:
            parts.append(f'<circle cx="{legend_x + 12}" cy="98" r="5" fill="{colour}"/>')
        parts.append(text(legend_x + 32, 103, name, colour=INK))
        legend_x += 60 + 8 * len(name)
    for i in range(6):
        x, y = x_max * i / 5, y_max * i / 5
        parts.append(f'<path d="M{left},{sy(y):.1f} H{right}" stroke="{AXIS if i == 0 else GRID}"/>')
        parts.append(text(left - 10, sy(y) + 5, f"{y:g}", anchor="end"))
        parts.append(text(sx(x), bottom + 24, f"{x:g}", anchor="middle"))
    parts.append(text((left + right) / 2, bottom + 52, x_name, anchor="middle"))
    parts.append(text(28, (top + bottom) / 2, y_name, anchor="middle",
                      extra=f'transform="rotate(-90 28 {(top + bottom) / 2})"'))
    for _, colour, points, line, marker in series:
        if line:
            path = " L".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in points)
            parts.append(f'<path d="M{path}" fill="none" stroke="{colour}" stroke-width="2" '
                         'stroke-linejoin="round" stroke-linecap="round"/>')
        if marker:
            parts += [f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="5" fill="{colour}" '
                      'stroke="#ffffff" stroke-width="2"/>' for x, y in points]
    for x, y, dx, dy, note in notes:
        parts.append(text(sx(x) + dx, sy(y) + dy, note, 15, INK, "middle"))
    return page(title, subtitle, parts)


def load(name):
    with open(RESULTS / name, newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def build():
    times = load("1_response_time.csv")
    rows = [(r["case"], float(r["median"])) for r in times]
    median = dict(rows)
    yield "1_response_time", bar_chart(
        f"A cache hit is about {median['MISS'] / median['HIT']:.0f} times faster than a miss",
        f"Median response time, {times[0]['n']} requests per case, 10 KB page, "
        "origin delay 50 ms", rows, "ms")

    rates = load("2_hit_rate.csv")

    def curve(exponent):
        return [(100 * float(r["cache_share"]), 100 * float(r["hit_rate"]))
                for r in rates if float(r["zipf_exponent"]) == exponent]
    web, equal = curve(0.8), curve(0)
    x, y = web[3]
    x2, y2 = equal[3]
    yield "2_hit_rate", line_chart(
        f"A cache holding {x:.0f}% of the pages answers {y:.0f}% of the requests",
        "Simulation with the real cache code: 200 equal-size pages, LRU, mean of 5 runs",
        [("Some pages popular (Zipf 0.8)", BLUE, web, True, True),
         ("All pages equally popular", ORANGE, equal, True, True)],
        "Cache size (% of all pages that fit)", "Hit rate (%)", 100, 100,
        [(x, y, 0, -14, f"{y:.0f}%"), (x2, y2, 8, 26, f"{y2:.0f}%")])

    delays = load("3_average_delay.csv")
    worst = max(abs(float(r["measured_ms"]) - float(r["predicted_ms"])) for r in delays)
    yield "3_average_delay", line_chart(
        f"The hit-rate formula predicts the delay to within {math.ceil(worst * 100) / 100:.2f} ms",
        f"Mean of {delays[0]['n']} requests per point. Prediction: h × T(hit) + (1 − h) × T(miss)",
        [("Predicted", SOFT, [(100 * float(r["hit_rate"]), float(r["predicted_ms"]))
                              for r in delays], True, False),
         ("Measured", BLUE, [(100 * float(r["hit_rate"]), float(r["measured_ms"]))
                             for r in delays], False, True)],
        "Hit rate (%)", "Average delay (ms)", 100, 75)


def main():
    for name, svg in build():
        source = RESULTS / f"{name}.svg"
        source.write_text(svg, encoding="utf-8")
        print(source.name)
        picture = source.with_suffix(".png")
        picture.unlink(missing_ok=True)
        if EDGE.exists():
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
                subprocess.run([
                    str(EDGE), "--headless", "--disable-gpu", "--hide-scrollbars",
                    "--force-device-scale-factor=2", f"--window-size={WIDTH},{HEIGHT}",
                    f"--user-data-dir={profile}", f"--screenshot={picture}",
                    source.as_uri()], capture_output=True, timeout=40)
                # Edge may still be writing when its first process returns.
                deadline = time.monotonic() + 20
                while not picture.exists() and time.monotonic() < deadline:
                    time.sleep(0.2)
            print(picture.name, "" if picture.exists() else "FAILED")


if __name__ == "__main__":
    main()
