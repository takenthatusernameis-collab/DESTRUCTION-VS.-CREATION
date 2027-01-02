import errno
import gzip
import hashlib
import io
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from paper_factory.public_http import (
    PublicDataTransportError,
    PublicJsonClient,
    PublicResponseSizeLimitError,
    _RejectRedirects,
)


class FakeHeaders(dict):
    pass


class FakeResponse:
    def __init__(self, body=b'{"ok":true}', url="https://data.example.com/public/instruments",
                 content_type="application/json", content_encoding=None):
        self.body = body
        self.url = url
        self.headers = FakeHeaders({"Content-Type": content_type})
        if content_encoding:
            self.headers["Content-Encoding"] = content_encoding

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        return self.body[:size]


class RecordingOpener:
    def __init__(self, response=None):
        self.response = response or FakeResponse()
        self.request = None
        self.timeout = None

    def __call__(self, request, timeout):
        self.request = request
        self.timeout = timeout
        return self.response


ROUTES = {
    "instruments": "/public/instruments",
    "quotes": "/public/quotes",
    "candles": "/public/candles",
}


class PublicHttpTests(unittest.TestCase):
    def test_connection_reset_retries_same_opaque_get_and_records_attempts(self):
        requests = []
        events = []

        def reset_once_then_succeed(request, timeout):
            requests.append(request.full_url)
            if len(requests) == 1:
                raise URLError(ConnectionResetError(
                    errno.ECONNRESET, "Connection reset by peer"
                ))
            return FakeResponse(url=request.full_url)

        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            opener=reset_once_then_succeed,
            observer=events.append,
        )
        params = {
            "version": "v1", "closed": True, "limit": 100,
            "after_cursor": "opaque-cursor",
        }
        with patch("paper_factory.public_http.time.sleep") as sleep:
            self.assertEqual(client.get_json("events", params), {"ok": True})

        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertIn("after_cursor=opaque-cursor", requests[0])
        sleep.assert_called_once_with(0.25)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "success")
        self.assertEqual(events[0]["transport_attempts"], 2)
        self.assertNotIn("opaque-cursor", repr(events[0]))

    def test_transient_connection_reset_stops_after_bounded_attempts(self):
        attempts = []
        events = []

        def always_reset(request, timeout):
            attempts.append(request.full_url)
            raise URLError(ConnectionResetError(
                errno.ECONNRESET, "Connection reset by peer"
            ))

        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            opener=always_reset,
            observer=events.append,
            max_transport_retries=2,
        )
        with patch("paper_factory.public_http.time.sleep") as sleep:
            with self.assertRaisesRegex(
                PublicDataTransportError, "Connection reset by peer"
            ):
                client.get_json("events", {"limit": 100})

        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(attempts[1], attempts[2])
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "error")
        self.assertEqual(events[0]["transport_attempts"], 3)
        self.assertEqual(events[0]["error_class"], "PublicDataTransportError")

    def test_transport_retry_budget_is_bounded(self):
        for retries in (-1, 6, True, 1.5):
            with self.subTest(retries=retries):
                with self.assertRaises(ValueError):
                    PublicJsonClient(
                        base_url="https://data.example.com",
                        routes=ROUTES,
                        max_transport_retries=retries,
                    )

    def test_default_json_fraction_decoder_remains_float_for_other_adapters(self):
        opener = RecordingOpener(FakeResponse(body=b'{"price":0.1}'))
        client = PublicJsonClient(
            base_url="https://data.example.com", routes=ROUTES, opener=opener
        )
        value = client.get_instruments()["price"]
        self.assertIs(type(value), float)

    def test_get_only_json_transport(self):
        opener = RecordingOpener()
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES, opener=opener)
        self.assertEqual(client.get_instruments(), {"ok": True})
        self.assertEqual(opener.request.get_method(), "GET")
        self.assertIsNone(opener.request.get_header("Authorization"))
        self.assertEqual(opener.request.get_header("Accept"), "*/*")
        self.assertEqual(opener.request.get_header("User-agent"), "curl/8.5.0")
        self.assertEqual(opener.request.get_header("Accept-encoding"), "gzip")

    def test_http_error_includes_safe_header_and_body_diagnostics(self):
        def rejecting_opener(request, timeout):
            raise HTTPError(
                request.full_url, 406, "Not Acceptable",
                {
                    "Content-Type": "text/html",
                    "Server": "edge-proxy",
                    "CF-Ray": "abc123",
                    "Set-Cookie": "must-not-be-logged",
                },
                io.BytesIO(b"request rejected by upstream edge policy"),
            )

        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes=ROUTES,
            opener=rejecting_opener,
        )
        with self.assertRaises(PublicDataTransportError) as caught:
            client.get_instruments()
        message = str(caught.exception)
        self.assertIn("HTTP 406: Not Acceptable", message)
        self.assertIn("Content-Type=text/html", message)
        self.assertIn("Server=edge-proxy", message)
        self.assertIn("CF-Ray=abc123", message)
        self.assertIn("request rejected by upstream edge policy", message)
        self.assertNotIn("Set-Cookie", message)
        self.assertNotIn("must-not-be-logged", message)
        self.assertNotIn("https://data.example.com", message)

    def test_http_error_body_excerpt_is_bounded(self):
        def rejecting_opener(request, timeout):
            raise HTTPError(
                request.full_url, 406, "Not Acceptable",
                {"Content-Type": "text/plain"},
                io.BytesIO(b"x" * 2048),
            )

        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes=ROUTES,
            opener=rejecting_opener,
        )
        with self.assertRaises(PublicDataTransportError) as caught:
            client.get_instruments()
        self.assertIn("[truncated]", str(caught.exception))
        self.assertLess(len(str(caught.exception)), 900)

    def test_gzip_response_is_decompressed(self):
        opener = RecordingOpener(FakeResponse(
            body=gzip.compress(b'{"ok":true}'),
            content_encoding="gzip",
        ))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes=ROUTES,
            opener=opener,
        )
        self.assertEqual(client.get_instruments(), {"ok": True})

    def test_gzip_expansion_respects_decompressed_size_limit(self):
        opener = RecordingOpener(FakeResponse(
            body=gzip.compress(b"x" * 2048),
            content_encoding="gzip",
        ))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes=ROUTES,
            max_response_bytes=1024,
            opener=opener,
        )
        with self.assertRaisesRegex(
            PublicResponseSizeLimitError, "decompressed.*size limit"
        ):
            client.get_instruments()

    def test_invalid_gzip_response_is_rejected(self):
        opener = RecordingOpener(FakeResponse(
            body=b"not a gzip stream",
            content_encoding="gzip",
        ))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes=ROUTES,
            opener=opener,
        )
        with self.assertRaisesRegex(PublicDataTransportError, "invalid gzip stream"):
            client.get_instruments()

    def test_unsupported_content_encoding_is_rejected(self):
        opener = RecordingOpener(FakeResponse(content_encoding="br"))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes=ROUTES,
            opener=opener,
        )
        with self.assertRaisesRegex(PublicDataTransportError, "unsupported.*encoding"):
            client.get_instruments()

    def test_query_params_are_encoded(self):
        opener = RecordingOpener()
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES, opener=opener)
        client.get_quotes({"symbol": "BTC/USDT", "depth": 10})
        self.assertIn("symbol=BTC%2FUSDT", opener.request.full_url)
        self.assertIn("depth=10", opener.request.full_url)

    def test_custom_named_public_routes_remain_get_only_and_allowlisted(self):
        routes = {"events": "/events/keyset", "markets": "/markets/keyset"}
        opener = RecordingOpener(FakeResponse(url="https://data.example.com/events/keyset"))
        client = PublicJsonClient(base_url="https://data.example.com", routes=routes, opener=opener)
        self.assertEqual(client.get_json("events", {"version": "v1", "closed": False}), {"ok": True})
        self.assertEqual(opener.request.get_method(), "GET")
        self.assertIn("version=v1", opener.request.full_url)
        self.assertIn("closed=false", opener.request.full_url)
        with self.assertRaises(PublicDataTransportError):
            client.get_json("orders")

    def test_empty_or_malformed_route_allowlists_are_rejected(self):
        for routes in ({}, {"Bad Route": "/events/keyset"}, {"events": None}):
            with self.subTest(routes=routes):
                with self.assertRaises(ValueError):
                    PublicJsonClient(base_url="https://data.example.com", routes=routes)

    def test_unknown_route_rejected(self):
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES)
        with self.assertRaises(PublicDataTransportError):
            client.get_json("orders")

    def test_http_and_embedded_credentials_rejected(self):
        for url in ("http://data.example.com", "https://user:pass@data.example.com",
                    "https://data.example.com/private/path"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    PublicJsonClient(base_url=url, routes=ROUTES)

    def test_route_traversal_rejected(self):
        routes = dict(ROUTES)
        routes["quotes"] = "/public/../private/orders"
        with self.assertRaises(ValueError):
            PublicJsonClient(base_url="https://data.example.com", routes=routes)

    def test_encoded_route_traversal_rejected(self):
        routes = dict(ROUTES)
        routes["quotes"] = "/public/%2e%2e/private/orders"
        with self.assertRaises(ValueError):
            PublicJsonClient(base_url="https://data.example.com", routes=routes)

    def test_default_redirect_handler_refuses_redirects_before_following(self):
        handler = _RejectRedirects()
        request = Request("https://data.example.com/public/instruments")
        redirected = handler.redirect_request(
            request, None, 302, "Found", {}, "https://other.example.net/redirect"
        )
        self.assertIsNone(redirected)

    def test_cross_origin_redirect_rejected(self):
        opener = RecordingOpener(FakeResponse(url="https://other.example.net/redirect"))
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES, opener=opener)
        with self.assertRaises(PublicDataTransportError):
            client.get_instruments()

    def test_non_json_content_type_rejected(self):
        opener = RecordingOpener(FakeResponse(content_type="text/html"))
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES, opener=opener)
        with self.assertRaises(PublicDataTransportError):
            client.get_instruments()

    def test_oversized_response_rejected(self):
        opener = RecordingOpener(FakeResponse(body=b' ' * 2048))
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES,
                                  max_response_bytes=1024, opener=opener)
        with self.assertRaises(PublicDataTransportError):
            client.get_instruments()

    def test_malformed_json_rejected(self):
        opener = RecordingOpener(FakeResponse(body=b'{not json'))
        client = PublicJsonClient(base_url="https://data.example.com", routes=ROUTES, opener=opener)
        with self.assertRaises(PublicDataTransportError):
            client.get_instruments()

    def test_observer_records_bounded_request_timing_and_gzip_sizes_without_cursor(self):
        raw = b'{"ok":true}'
        encoded = gzip.compress(raw)
        events = []
        opener = RecordingOpener(FakeResponse(
            body=encoded, content_encoding="gzip",
        ))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            opener=opener,
            observer=events.append,
        )
        self.assertEqual(client.get_json("events", {
            "version": "v1", "closed": False, "limit": 100,
            "after_cursor": "opaque-cursor-secret",
        }), {"ok": True})
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["event"], "http_request")
        self.assertEqual(event["route"], "events")
        self.assertEqual(event["protocol_version"], "v1")
        self.assertFalse(event["closed"])
        self.assertEqual(event["requested_page_limit"], 100)
        self.assertEqual(event["cursor_sha256"], hashlib.sha256(
            b"opaque-cursor-secret"
        ).hexdigest())
        self.assertEqual(event["compressed_bytes"], len(encoded))
        self.assertEqual(event["decompressed_bytes"], len(raw))
        self.assertTrue(event["compressed_bytes_complete"])
        self.assertTrue(event["decompressed_bytes_complete"])
        self.assertEqual(event["outcome"], "success")
        self.assertIsNone(event["error_class"])
        self.assertGreaterEqual(event["elapsed_ms"], 0)
        self.assertGreaterEqual(event["json_parse_ms"], 0)
        self.assertNotIn("opaque-cursor-secret", repr(event))

    def test_observer_records_oversized_decompressed_response_measurements(self):
        encoded = gzip.compress(b"x" * 2048)
        events = []
        opener = RecordingOpener(FakeResponse(
            body=encoded, content_encoding="gzip",
        ))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            max_response_bytes=1024,
            opener=opener,
            observer=events.append,
        )
        with self.assertRaises(PublicResponseSizeLimitError):
            client.get_json("events", {"version": "v2", "closed": True, "limit": 1})
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["outcome"], "error")
        self.assertEqual(event["error_class"], "PublicResponseSizeLimitError")
        self.assertEqual(event["compressed_bytes"], len(encoded))
        self.assertEqual(event["decompressed_bytes"], 1025)
        self.assertTrue(event["compressed_bytes_complete"])
        self.assertFalse(event["decompressed_bytes_complete"])
        self.assertIsNone(event["cursor_sha256"])

    def test_observer_failure_does_not_change_successful_request(self):
        opener = RecordingOpener()
        def broken_observer(_event):
            raise RuntimeError("telemetry sink unavailable")
        client = PublicJsonClient(
            base_url="https://data.example.com", routes=ROUTES,
            opener=opener, observer=broken_observer,
        )
        self.assertEqual(client.get_instruments(), {"ok": True})


    def test_observer_marks_compressed_size_measurement_as_truncated(self):
        events = []
        opener = RecordingOpener(FakeResponse(body=b"x" * 2048))
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            max_response_bytes=1024,
            opener=opener,
            observer=events.append,
        )
        with self.assertRaises(PublicResponseSizeLimitError):
            client.get_json("events", {"limit": 100})
        self.assertEqual(events[0]["compressed_bytes"], 1025)
        self.assertFalse(events[0]["compressed_bytes_complete"])
        self.assertIsNone(events[0]["decompressed_bytes"])
        self.assertIsNone(events[0]["decompressed_bytes_complete"])

    def test_observer_records_http_status_without_inventing_response_size(self):
        events = []
        def rejecting_opener(request, timeout):
            raise HTTPError(
                request.full_url, 429, "Too Many Requests",
                {"Retry-After": "30"}, io.BytesIO(b""),
            )
        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            opener=rejecting_opener,
            observer=events.append,
        )
        with self.assertRaises(PublicDataTransportError):
            client.get_json("events", {"version": "v1", "closed": False, "limit": 100})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["http_status"], 429)
        self.assertEqual(events[0]["error_class"], "PublicDataTransportError")
        self.assertEqual(events[0]["retry_after"], "30")
        self.assertIsNone(events[0]["compressed_bytes"])
        self.assertIsNone(events[0]["decompressed_bytes"])
        self.assertIsNone(events[0]["compressed_bytes_complete"])
        self.assertIsNone(events[0]["decompressed_bytes_complete"])


    def test_response_body_connection_reset_retries_same_cursor_and_discards_stale_status(self):
        requests = []
        events = []
        params = {
            "version": "v1",
            "closed": True,
            "limit": 100,
            "after_cursor": "opaque-cursor",
        }

        class ResetDuringReadResponse(FakeResponse):
            status = 200

            def read(self, size=-1):
                raise ConnectionResetError(
                    errno.ECONNRESET, "Connection reset while reading response body"
                )

        def opener(request, timeout):
            requests.append((request.full_url, request.get_method(), timeout))
            if len(requests) == 1:
                return ResetDuringReadResponse(url=request.full_url)
            raise URLError(ConnectionResetError(
                errno.ECONNRESET, "Connection reset before response"
            ))

        client = PublicJsonClient(
            base_url="https://data.example.com",
            routes={"events": "/events/keyset"},
            opener=opener,
            observer=events.append,
        )
        with patch("paper_factory.public_http.time.sleep") as sleep:
            with self.assertRaisesRegex(
                PublicDataTransportError, "Connection reset"
            ):
                client.get_json("events", params)

        self.assertEqual(len(requests), 3)
        self.assertEqual({request[0] for request in requests}, {requests[0][0]})
        self.assertEqual([request[1] for request in requests], ["GET", "GET", "GET"])
        self.assertIn("after_cursor=opaque-cursor", requests[0][0])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.5])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "error")
        self.assertEqual(events[0]["transport_attempts"], 3)
        # The first response exposed HTTP 200 before its body failed. Metrics
        # must describe the terminal attempt, not the discarded partial response.
        self.assertIsNone(events[0]["http_status"])
        self.assertNotIn("opaque-cursor", repr(events[0]))


if __name__ == "__main__":
    unittest.main()
