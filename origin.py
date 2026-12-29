"""Test origin server. Each path shows one caching situation.

    uv run python origin.py --port 9000 --delay 0.3

It uses Python's own http.server on purpose: the proxy is then tested against
an HTTP implementation that is not ours. POST or PUT to a path changes its
content to a new version.
"""

import argparse
import hashlib
import sys
import threading
import time
from collections import Counter
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PAGES = {
    "/static": {"Cache-Control": "max-age=10"},
    "/no-store": {"Cache-Control": "no-store"},
    "/private": {"Cache-Control": "private, max-age=60"},
    "/no-cache": {"Cache-Control": "no-cache"},
    "/must-revalidate": {"Cache-Control": "max-age=10, must-revalidate"},
    "/shared": {"Cache-Control": "max-age=0, s-maxage=60"},
    "/expires": {"Expires": 60},          # seconds from now
    "/heuristic": {"Last-Modified": 1_700_000_000},  # November 2023
    "/vary": {"Cache-Control": "max-age=60", "Vary": "Accept-Language"},
    "/chunked": {"Cache-Control": "max-age=60"},
    "/cookie": {"Set-Cookie": "session=abc"},
    "/last-modified": {"Cache-Control": "no-cache", "Last-Modified": 1_700_000_000},
}


class Origin(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, host="127.0.0.1", port=9000, delay=0, clock=time.time, verbose=False):
        super().__init__((host, port), Handler)
        self.port = self.server_address[1]
        self.delay = delay
        self.clock = clock
        self.verbose = verbose
        self.versions = Counter()
        self.requests = []  # (method, path, status), for the tests
        self.last_headers = None

    def handle_error(self, request, client_address):
        # A client that gives up early (the timeout test) is not our error.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def date_time_string(self, timestamp=None):
        return formatdate(self.server.clock() if timestamp is None else timestamp, usegmt=True)

    def log_message(self, format, *args):
        if self.server.verbose:
            print("  origin:", format % args, flush=True)

    def do_GET(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        time.sleep(float(query.get("delay", self.server.delay)))

        # /obj/<n>?size=1000&max_age=60 is used by the experiments.
        if url.path.startswith("/obj/"):
            headers = {"Cache-Control": f"max-age={int(query.get('max_age', 60))}"}
        elif url.path in PAGES:
            headers = dict(PAGES[url.path])
        else:
            return self.reply(404, {}, b"no such page\n")

        body = f"{url.path} version {self.server.versions[url.path] + 1}\n".encode()
        if url.path == "/vary":
            body += f"language: {self.headers.get('Accept-Language')}\n".encode()
        if "size" in query:
            body = body.ljust(int(query["size"]), b".")
        if "Expires" in headers:
            headers["Expires"] = self.date_time_string(self.server.clock() + headers["Expires"])
        if "Last-Modified" in headers:
            headers["Last-Modified"] = self.date_time_string(
                headers["Last-Modified"] + self.server.versions[url.path])
        else:
            headers["ETag"] = '"%s"' % hashlib.sha256(body).hexdigest()[:12]

        if (headers.get("ETag", "-") == self.headers.get("If-None-Match")
                or headers.get("Last-Modified", "-") == self.headers.get("If-Modified-Since")):
            return self.reply(304, headers, b"")
        self.reply(200, headers, body, chunked=url.path == "/chunked")

    do_HEAD = do_GET

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path = urlsplit(self.path).path
        self.server.versions[path] += 1
        self.reply(200, {}, f"{path} changed\n".encode())

    do_PUT = do_POST

    def reply(self, status, headers, body, chunked=False):
        self.server.requests.append((self.command, self.path, status))
        self.server.last_headers = self.headers
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
            body = b"".join(b"%x\r\n%s\r\n" % (len(c), c) for c in (body[:5], body[5:])) + b"0\r\n\r\n"
        elif status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description="Test origin server")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--delay", type=float, default=0.3, help="seconds per GET")
    args = parser.parse_args()
    server = Origin(port=args.port, delay=args.delay, verbose=True)
    print(f"Origin on http://127.0.0.1:{server.port}, delay {args.delay} s", flush=True)
    print("Pages:", " ".join(PAGES), "/obj/<n>", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
