"""Unit tests for the WireLog client. Uses only stdlib (no pytest)."""

from __future__ import annotations

import json
import os
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any
from unittest import mock

from wirelog import WireLog
from wirelog.client import _bucket, _choice_assignment_id, _subject_hash


class MockHandler(BaseHTTPRequestHandler):
    """Simple mock WireLog API server."""

    last_request: dict[str, Any] = {}
    response_body: dict[str, Any] = {"accepted": 1}
    response_status: int = 200
    response_headers: dict[str, str] = {}

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        MockHandler.last_request = {
            "path": self.path,
            "headers": dict(self.headers),
            "body": json.loads(body) if body else {},
        }
        self.send_response(MockHandler.response_status)
        self.send_header("Content-Type", "application/json")
        for key, value in MockHandler.response_headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(json.dumps(MockHandler.response_body).encode())

    def do_GET(self) -> None:
        MockHandler.last_request = {
            "path": self.path,
            "headers": dict(self.headers),
            "body": {},
        }
        self.send_response(MockHandler.response_status)
        self.send_header("Content-Type", "application/json")
        for key, value in MockHandler.response_headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(json.dumps(MockHandler.response_body).encode())

    def log_message(self, format: str, *args: Any) -> None:
        pass  # Suppress request logging


class TestWireLogClient(unittest.TestCase):
    server: HTTPServer
    thread: Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), MockHandler)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.thread.join(timeout=1)
        cls.server.server_close()

    def _client(self) -> WireLog:
        port = self.server.server_address[1]
        return WireLog(api_key="sk_test_key", host=f"http://127.0.0.1:{port}", flush_interval=0)

    def setUp(self) -> None:
        MockHandler.response_body = {"accepted": 1}
        MockHandler.response_status = 200
        MockHandler.response_headers = {}
        MockHandler.last_request = {}

    def test_track_sends_event(self) -> None:
        MockHandler.response_body = {"accepted": 1}
        MockHandler.response_status = 200
        client = self._client()

        result = client.track("signup", user_id="u_123", event_properties={"plan": "free"})

        self.assertEqual(result, {"accepted": 1})
        self.assertEqual(MockHandler.last_request["path"], "/track")
        self.assertEqual(MockHandler.last_request["body"]["event_type"], "signup")
        self.assertEqual(MockHandler.last_request["body"]["user_id"], "u_123")
        self.assertEqual(
            MockHandler.last_request["body"]["event_properties"], {"plan": "free"}
        )
        self.assertIn("insert_id", MockHandler.last_request["body"])
        self.assertIn("time", MockHandler.last_request["body"])

    def test_track_batch(self) -> None:
        MockHandler.response_body = {"accepted": 2}
        MockHandler.response_status = 200
        client = self._client()

        events = [
            {"event_type": "page_view", "user_id": "u_1"},
            {"event_type": "click", "user_id": "u_2"},
        ]
        result = client.track_batch(
            events,
            origin="client",
            client_originated=True,
        )

        self.assertEqual(result, {"accepted": 2})
        self.assertEqual(MockHandler.last_request["body"]["events"], events)
        self.assertEqual(MockHandler.last_request["body"]["origin"], "client")
        self.assertEqual(
            MockHandler.last_request["body"]["clientOriginated"], True
        )

    def test_track_with_origin_hints(self) -> None:
        MockHandler.response_body = {"accepted": 1}
        MockHandler.response_status = 200
        client = self._client()

        result = client.track(
            "purchase",
            user_id="u_123",
            origin="server",
            client_originated=False,
        )

        self.assertEqual(result, {"accepted": 1})
        self.assertEqual(MockHandler.last_request["body"]["origin"], "server")
        self.assertEqual(
            MockHandler.last_request["body"]["clientOriginated"], False
        )

    def test_query(self) -> None:
        MockHandler.response_body = {"rows": [{"count": 42}]}
        MockHandler.response_status = 200
        client = self._client()

        result = client.query("* | last 7d | count")

        self.assertEqual(result, {"rows": [{"count": 42}]})
        self.assertEqual(MockHandler.last_request["path"], "/query")
        self.assertEqual(
            MockHandler.last_request["body"]["q"], "* | last 7d | count"
        )
        self.assertEqual(MockHandler.last_request["body"]["format"], "llm")

    def test_identify(self) -> None:
        MockHandler.response_body = {"ok": True}
        MockHandler.response_status = 200
        client = self._client()

        result = client.identify(
            "alice@example.com",
            device_id="dev_123",
            user_properties={"email": "alice@example.com", "plan": "pro"},
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(MockHandler.last_request["path"], "/identify")
        self.assertEqual(
            MockHandler.last_request["body"]["user_id"], "alice@example.com"
        )
        self.assertEqual(
            MockHandler.last_request["body"]["device_id"], "dev_123"
        )

    def test_api_key_header(self) -> None:
        MockHandler.response_body = {"accepted": 1}
        MockHandler.response_status = 200
        client = self._client()

        client.track("test")

        self.assertEqual(
            MockHandler.last_request["headers"]["X-Api-Key"], "sk_test_key"
        )

    def test_host_is_required(self) -> None:
        with mock.patch.dict(os.environ, clear=True):
            with self.assertRaisesRegex(ValueError, "host is required"):
                WireLog(api_key="sk_test")
            disabled = WireLog(api_key="sk_test", disabled=True)
            self.assertIsNone(disabled.track("ignored"))
            with self.assertRaisesRegex(ValueError, "host is required"):
                disabled.query("* | count")

    def test_host_from_environment(self) -> None:
        with mock.patch.dict(os.environ, {"WIRELOG_HOST": "https://wirelog.example.com/"}, clear=True):
            client = WireLog(flush_interval=0)
        self.assertEqual(client.host, "https://wirelog.example.com")
        self.assertEqual(client.api_key, "")

    def test_host_trailing_slash_stripped(self) -> None:
        client = WireLog(api_key="sk_test", host="https://wirelog.example.com/")
        self.assertEqual(client.host, "https://wirelog.example.com")

    def test_choice_requires_explicit_subject(self) -> None:
        client = self._client()

        with self.assertRaisesRegex(ValueError, "wirelog.choice requires"):
            client.choice("landing_h1", ["Welcome", "Build now"])

    def test_choice_after_identify_logs_exposure(self) -> None:
        MockHandler.response_body = {"ok": True}
        client = self._client()
        client.identify("u_123", device_id="dev_123")
        MockHandler.response_body = {"accepted": 1}

        value = client.choice(
            "landing_h1",
            ["Welcome to our site", "The best site in the world"],
        )

        self.assertIn(value, ["Welcome to our site", "The best site in the world"])
        self.assertEqual(MockHandler.last_request["path"], "/track")
        self.assertEqual(
            MockHandler.last_request["body"]["event_type"], "wirelog.exposure"
        )
        props = MockHandler.last_request["body"]["event_properties"]
        self.assertEqual(props["choice_key"], "landing_h1")
        self.assertEqual(props["choice_kind"], "choice")
        self.assertEqual(props["randomization_unit"], "user_id")
        self.assertEqual(MockHandler.last_request["body"]["user_id"], "u_123")
        self.assertEqual(client.choice_stats()["exposure_count"], 1)

    def test_choice_assignment_with_explicit_subject_and_weights(self) -> None:
        client = self._client()

        assignment = client.assignment(
            "checkout_cta",
            [
                {"key": "control", "value": "Start free", "weight": 1},
                {"key": "direct", "value": "Build now", "weight": 99},
            ],
            subject={"account_id": "acct_123"},
            unit="account_id",
            expose=False,
        )

        self.assertEqual(assignment["choice_key"], "checkout_cta")
        self.assertEqual(assignment["randomization_unit"], "account_id")
        self.assertTrue(assignment["assignment_id"].startswith("chas_"))
        self.assertNotEqual(MockHandler.last_request.get("path"), "/track")

    def test_choice_allocation_fallback(self) -> None:
        client = self._client()

        assignment = client.assignment(
            "landing_h1",
            ["A", "B"],
            subject={"user_id": "u_123"},
            allocation=0,
            fallback="fallback",
        )

        self.assertEqual(assignment["value"], "fallback")
        self.assertEqual(assignment["reason"], "not_allocated")
        self.assertFalse(assignment["exposure_allowed"])

    def test_choice_version_ignores_localized_payload_changes(self) -> None:
        client = self._client()

        english = client.assignment(
            "landing_h1",
            [
                {"key": "welcome", "value": "Welcome to our site", "weight": 50},
                {"key": "best", "value": "The best site in the world", "weight": 50},
            ],
            subject={"user_id": "u_123"},
            expose=False,
        )
        spanish = client.assignment(
            "landing_h1",
            [
                {"key": "welcome", "value": "Bienvenido a nuestro sitio", "weight": 50},
                {"key": "best", "value": "El mejor sitio del mundo", "weight": 50},
            ],
            subject={"user_id": "u_123"},
            expose=False,
        )

        self.assertEqual(spanish["choice_version"], english["choice_version"])
        self.assertEqual(spanish["assignment_id"], english["assignment_id"])
        self.assertEqual(spanish["variant_key"], english["variant_key"])

    def test_choice_seed_preserves_assignment_across_api_key_rotation(self) -> None:
        variants = [
            {"key": "welcome", "value": "Welcome", "weight": 50},
            {"key": "best", "value": "Best", "weight": 50},
        ]
        old_key = WireLog(api_key="pk_old", host=self._client().host, choice_seed="proj_stable", flush_interval=0)
        new_key = WireLog(api_key="pk_new", host=self._client().host, choice_seed="proj_stable", flush_interval=0)

        first = old_key.assignment(
            "landing_h1",
            variants,
            subject={"user_id": "u_123"},
            expose=False,
        )
        second = new_key.assignment(
            "landing_h1",
            variants,
            subject={"user_id": "u_123"},
            expose=False,
        )

        self.assertEqual(second["assignment_id"], first["assignment_id"])
        self.assertEqual(second["variant_key"], first["variant_key"])

    def test_choice_warns_when_one_key_uses_mixed_units(self) -> None:
        client = self._client()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            client.assignment(
                "landing_h1",
                ["A", "B"],
                subject={"user_id": "u_123"},
                expose=False,
            )
            client.assignment(
                "landing_h1",
                ["A", "B"],
                subject={"device_id": "dev_123"},
                expose=False,
            )

        self.assertEqual(len(caught), 1)
        self.assertIn("used randomization unit 'user_id'", str(caught[0].message))

    def test_choice_hash_helpers(self) -> None:
        bucket = _bucket("pk_test", "production", "landing_h1", "landing_h1:variant", "u_123")

        self.assertGreaterEqual(bucket, 0)
        self.assertLess(bucket, 100000)
        self.assertEqual(
            _subject_hash("u_123"),
            "sha256:680902f208acb3c75e49c7b57305379bbffc534c7d5e024da391485ddbcbdcf7",
        )
        self.assertEqual(
            _choice_assignment_id("pk_test", "production", "landing_h1", "v1", "u_123"),
            "chas_e8e74cc8e50cca52a3eeb3775cb79427",
        )


if __name__ == "__main__":
    unittest.main()
