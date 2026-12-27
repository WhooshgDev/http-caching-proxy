"""Reading and writing HTTP/1.1 messages on a byte stream (RFC 9112).

An HTTP message is a start line, header lines, an empty line and an optional
body. The difficult part is knowing where the body ends; see read_body().
"""

MAX_LINE = 16 * 1024
MAX_HEADERS = 200
MAX_BODY = 64 * 1024 * 1024

# Headers that concern one connection only. A proxy must not forward them
# (RFC 9110 section 7.6.1).
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
}


class HTTPError(Exception):
    """The message is malformed, truncated or too large."""

    def __init__(self, text, status=400):
        super().__init__(text)
        self.status = status


class Headers:
    """An ordered header list. Names are case-insensitive and may repeat."""

    def __init__(self, items=()):
        self.items = list(items)

    def get(self, name, default=None):
        """Return the value; repeated headers are joined with commas."""
        values = self.get_all(name)
        return ", ".join(values) if values else default

    def get_all(self, name):
        return [v for n, v in self.items if n.lower() == name.lower()]

    def add(self, name, value):
        self.items.append((name, str(value)))

    def remove(self, *names):
        drop = {n.lower() for n in names}
        self.items = [(n, v) for n, v in self.items if n.lower() not in drop]

    def set(self, name, value):
        self.remove(name)
        self.add(name, value)

    def copy(self):
        return Headers(self.items)

    def without_hop_by_hop(self):
        """Copy without hop-by-hop headers and those named in Connection."""
        named = {t.strip().lower() for t in self.get("Connection", "").split(",")}
        result = self.copy()
        result.remove(*(HOP_BY_HOP | named))
        return result

    def __contains__(self, name):
        return bool(self.get_all(name))

    def to_bytes(self):
        return "".join(f"{n}: {v}\r\n" for n, v in self.items).encode("latin-1")


class Request:
    def __init__(self, method, target, version, headers, body=b""):
        self.method = method
        self.target = target
        self.version = version
        self.headers = headers
        self.body = body

    def to_bytes(self):
        line = f"{self.method} {self.target} HTTP/1.1\r\n".encode("latin-1")
        return line + self.headers.to_bytes() + b"\r\n" + self.body


class Response:
    def __init__(self, status, reason, headers, body=b""):
        self.status = status
        self.reason = reason
        self.headers = headers
        self.body = body

    def to_bytes(self):
        line = f"HTTP/1.1 {self.status} {self.reason}\r\n".encode("latin-1")
        return line + self.headers.to_bytes() + b"\r\n" + self.body


def read_line(stream):
    line = stream.readline(MAX_LINE + 1)
    if len(line) > MAX_LINE:
        raise HTTPError("line too long", 431)
    if not line.endswith(b"\n"):
        raise HTTPError("connection closed in the middle of a message")
    return line.rstrip(b"\r\n").decode("latin-1")


def read_headers(stream):
    headers = Headers()
    while line := read_line(stream):
        name, colon, value = line.partition(":")
        # A space around the name is illegal and is used in smuggling attacks.
        if not colon or not name or name != name.strip() or " " in name:
            raise HTTPError(f"bad header line: {line!r}")
        headers.add(name, value.strip())
        if len(headers.items) > MAX_HEADERS:
            raise HTTPError("too many headers", 431)
    return headers


def read_exactly(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise HTTPError("body is shorter than announced")
    return data


def read_chunked(stream):
    """Decode a chunked body: hex size, data, ..., ending with a 0 chunk."""
    parts, total = [], 0
    while True:
        size_text = read_line(stream).partition(";")[0].strip()
        if not size_text or set(size_text) - set("0123456789abcdefABCDEF"):
            raise HTTPError("bad chunk size")
        size = int(size_text, 16)
        if size == 0:
            read_headers(stream)  # optional trailers, discarded
            return b"".join(parts)
        total += size
        if total > MAX_BODY:
            raise HTTPError("body too large", 413)
        parts.append(read_exactly(stream, size))
        if read_line(stream) != "":
            raise HTTPError("chunk is not followed by CRLF")


def content_length(headers):
    values = {v.strip() for v in headers.get("Content-Length", "").split(",")}
    if values == {""}:
        return None
    text = values.pop()
    if values or not (text.isascii() and text.isdigit()):
        raise HTTPError("bad Content-Length")
    if int(text) > MAX_BODY:
        raise HTTPError("body too large", 413)
    return int(text)


def read_body(stream, headers, until_close):
    """Find where the body ends (RFC 9112 section 6.3).

    1. Transfer-Encoding: chunked  -> read chunks until the 0-size chunk
    2. Content-Length              -> read exactly that many bytes
    3. neither: a request has no body; a response lasts until the close
    """
    encoding = headers.get("Transfer-Encoding")
    if encoding is not None:
        if encoding.strip().lower() != "chunked":
            raise HTTPError("unsupported Transfer-Encoding", 501)
        return read_chunked(stream)
    length = content_length(headers)
    if length is not None:
        return read_exactly(stream, length)
    if not until_close:
        return b""
    body = stream.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise HTTPError("body too large", 413)
    return body


def read_request_head(stream):
    """Read request line and headers. None means the client just closed."""
    if not stream.peek(1):
        return None
    parts = read_line(stream).split(" ")
    if len(parts) != 3 or not all(parts) or not parts[2].startswith("HTTP/1."):
        raise HTTPError("bad request line")
    request = Request(*parts, read_headers(stream))
    if "Transfer-Encoding" in request.headers and "Content-Length" in request.headers:
        raise HTTPError("both Transfer-Encoding and Content-Length")
    return request


def read_response(stream, method):
    while True:
        version, _, rest = read_line(stream).partition(" ")
        status, _, reason = rest.partition(" ")
        if not version.startswith("HTTP/1.") or len(status) != 3 or not status.isdigit():
            raise HTTPError("bad status line")
        response = Response(int(status), reason, read_headers(stream))
        if response.status >= 200:
            break  # 1xx responses are interim: skip them and read on
    if method != "HEAD" and response.status not in (204, 304):
        response.body = read_body(stream, response.headers, until_close=True)
    return response
