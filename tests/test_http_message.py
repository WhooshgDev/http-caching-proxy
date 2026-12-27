"""Unit tests for the HTTP parser, using bytes in memory instead of sockets."""

import io
import unittest

from http_message import Headers, HTTPError, read_request_head, read_response


def stream(data):
    return io.BufferedReader(io.BytesIO(data))


def response(data, method="GET"):
    return read_response(stream(data), method)


class BodyLength(unittest.TestCase):
    def test_content_length_stops_at_the_right_byte(self):
        self.assertEqual(response(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabcEXTRA").body, b"abc")

    def test_chunked(self):
        data = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"3;note=x\r\nabc\r\nA\r\n0123456789\r\n0\r\nTrailer: y\r\n\r\n")
        self.assertEqual(response(data).body, b"abc0123456789")

    def test_until_close(self):
        self.assertEqual(response(b"HTTP/1.0 200 OK\r\n\r\nall of it").body, b"all of it")

    def test_no_body_for_head_and_304(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n"
        self.assertEqual(response(head, "HEAD").body, b"")
        self.assertEqual(response(head.replace(b"200 OK", b"304 Not Modified")).body, b"")

    def test_interim_response_is_skipped(self):
        data = b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        self.assertEqual((response(data).status, response(data).body), (200, b"ok"))

    def test_broken_bodies(self):
        for rest in (b"Content-Length: 9\r\n\r\nshort",
                     b"Content-Length: -1\r\n\r\n",
                     b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nab",
                     b"Transfer-Encoding: chunked\r\n\r\nzz\r\n",
                     b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n"):
            with self.assertRaises(HTTPError, msg=rest):
                response(b"HTTP/1.1 200 OK\r\n" + rest)


class HeaderRules(unittest.TestCase):
    def test_case_and_repetition(self):
        headers = Headers([("Accept", "a"), ("ACCEPT", "b")])
        self.assertEqual(headers.get("accept"), "a, b")
        headers.set("accept", "c")
        self.assertEqual(headers.items, [("accept", "c")])

    def test_hop_by_hop(self):
        headers = Headers([("Connection", "close, X-One"), ("X-One", "1"), ("X-Two", "2")])
        self.assertEqual(headers.without_hop_by_hop().items, [("X-Two", "2")])

    def test_closed_connection_is_not_an_error(self):
        self.assertIsNone(read_request_head(stream(b"")))


if __name__ == "__main__":
    unittest.main()
