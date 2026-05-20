"""Tests that the background sender survives any answer and always ends."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import unittest
import warnings
from typing import Any, Callable
from unittest import mock

from wirelog import RateLimitConfig, WireLog, WireLogError
from wirelog.ratelimit import parse_retry_after

OK = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 14\r\n\r\n{"accepted":1}'
WAIT_S = 5.0


class RawServer:
    """Answers each request with the given bytes, exactly, then with OK.

    ``None`` leaves a request without an answer until the server closes.
    """

    def __init__(self, *answers: bytes | None) -> None:
        self._answers = list(answers)
        self._stopping = False
        self._held: list[socket.socket] = []
        self.requests: list[tuple[str, bytes]] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> RawServer:
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        # Closing a listener does not wake accept() everywhere; one more connection does.
        self._stopping = True
        socket.create_connection(self._listener.getsockname()).close()
        self._thread.join(timeout=WAIT_S)
        self._listener.close()
        for conn in self._held:
            conn.close()

    def events(self) -> list[str]:
        return [
            e["event_type"]
            for path, body in self.requests
            if path == "/track"
            for e in json.loads(body)["events"]
        ]

    def _serve(self) -> None:
        while True:
            conn, _ = self._listener.accept()
            if self._stopping:
                conn.close()
                return
            with conn.makefile("rb") as reader:
                path = reader.readline().split()[1].decode()
                length = 0
                for line in iter(reader.readline, b"\r\n"):
                    name, _, value = line.partition(b":")
                    if name.lower() == b"content-length":
                        length = int(value)
                self.requests.append((path, reader.read(length)))
            answer = self._answers.pop(0) if self._answers else OK
            if answer is None:
                self._held.append(conn)
                continue
            try:
                conn.sendall(answer)
            except OSError:
                pass
            conn.close()


def http(status: str, body: bytes, *headers: str) -> bytes:
    lines = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", *headers, "", ""]
    return "\r\n".join(lines).encode() + body


def drip(listener: socket.socket, stop: threading.Event) -> None:
    """Answer one request with a byte now and then, for ever."""
    conn, _ = listener.accept()
    with conn:
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
        while not stop.wait(0.02):
            try:
                conn.sendall(b"x")
            except OSError:
                return


class TestDelivery(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch("wirelog.client._RETRY_BASE_S", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.errors: list[Exception] = []

    def client(self, server: RawServer, **options: Any) -> WireLog:
        options.setdefault("flush_interval", 60.0)
        client = WireLog(
            api_key="sk_test",
            host=server.url,
            on_error=self.errors.append,
            rate_limit=RateLimitConfig(disabled=True),
            **options,
        )
        self.addCleanup(client.close)
        return client

    def ends(self, call: Callable[[], Any]) -> Any:
        """Run a call that must not block for ever."""
        result: list[Any] = []
        thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
        thread.start()
        thread.join(timeout=WAIT_S)
        self.assertFalse(thread.is_alive(), "the call never ended")
        return result[0]

    def test_a_query_ends_when_its_answer_does_not(self) -> None:
        stop = threading.Event()
        with socket.create_server(("127.0.0.1", 0)) as listener:
            server = threading.Thread(target=drip, args=(listener, stop), daemon=True)
            server.start()
            client = WireLog("sk_test", f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=1)
            self.addCleanup(client.close)

            def query() -> str:
                try:
                    client.query("* | count")
                except TimeoutError as e:
                    return str(e)
                return "no error"

            try:
                self.assertIn("did not end within 1 seconds", self.ends(query))
            finally:
                stop.set()
                server.join(timeout=WAIT_S)

    def test_a_bad_answer_does_not_stop_the_sender(self) -> None:
        for name, answer, sent in [
            ("not HTTP", b"garbage\r\n\r\n", ["one", "one", "two"]),
            ("no answer", b"", ["one", "one", "two"]),
            ("invalid JSON", http("200 OK", b"<html>", "Content-Type: application/json"), ["one", "two"]),
            ("invalid UTF-8", http("200 OK", b"\xff\xfe"), ["one", "two"]),
            ("cut short", OK[:-5], ["one", "two"]),
            ("refused", http("400 Bad Request", b"\xff"), ["one", "two"]),
            ("huge Retry-After", http("429 Slow down", b"", "Retry-After: " + "9" * 400), ["one", "one", "two"]),
        ]:
            with self.subTest(name), RawServer(answer) as server:
                with mock.patch("wirelog.client._RETRY_MAX_DELAY_S", 0.01):
                    client = self.client(server)
                    client.track("one")
                    self.assertTrue(self.ends(client.flush))
                    client.track("two")
                    self.assertTrue(self.ends(client.flush))
                self.assertEqual(server.events(), sent)

    def test_flush_and_close_end_when_the_server_never_answers(self) -> None:
        with RawServer(None) as server:
            client = self.client(server)
            client.track("one")
            started = time.monotonic()
            self.assertFalse(self.ends(lambda: client.flush(timeout=0.1)))
            self.assertLess(time.monotonic() - started, WAIT_S)

    def test_flush_from_on_error_ends(self) -> None:
        with RawServer(http("400 Bad Request", b"")) as server:
            answers: list[Any] = []
            client = self.client(server)
            client._on_error = lambda _e: answers.append(client.flush())
            client.track("one")
            self.assertTrue(self.ends(client.flush))
            self.assertEqual(answers, [False])

    def test_a_small_batch_is_sent_after_the_interval(self) -> None:
        with RawServer() as server:
            client = self.client(server, flush_interval=0.05)
            client.track("one")
            deadline = time.monotonic() + WAIT_S
            while not server.requests and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(server.events(), ["one"])

    def test_a_full_queue_drops_the_oldest_and_still_ends(self) -> None:
        with RawServer(None) as server:
            client = self.client(server, queue_size=3, batch_size=1, timeout=0.5)
            client.track("sending")
            deadline = time.monotonic() + WAIT_S
            while not server.requests and time.monotonic() < deadline:
                time.sleep(0.01)
            for i in range(5):
                client.track(f"e{i}")
            self.assertEqual([str(e) for e in self.errors], ["wirelog: event dropped (queue full)"] * 2)
            self.ends(client.close)
            self.assertEqual(server.events(), ["sending", "sending", "e2", "e3", "e4"])

    def test_one_unsendable_event_does_not_cost_the_others(self) -> None:
        circular: dict[str, Any] = {}
        circular["self"] = circular
        changed_later: dict[str, Any] = {}
        with RawServer() as server:
            client = self.client(server)
            client.track("nan", event_properties={"n": float("nan")})
            client.track("circular", event_properties=circular)
            client.track("good", event_properties=changed_later)
            changed_later["self"] = changed_later
            self.assertTrue(self.ends(client.flush))
            self.assertEqual(server.events(), ["good"])
            self.assertEqual(client.rate_limit_stats().dropped_payload_size, 2)

    def test_never_follows_a_redirect_with_the_key(self) -> None:
        with RawServer() as elsewhere:
            moved = http("302 Found", b"", f"Location: {elsewhere.url}/track")
            with RawServer(moved, moved) as server:
                client = self.client(server)
                client.track("one")
                self.assertTrue(self.ends(client.flush))
                self.assertIn("final address", str(self.errors[0]))
                with self.assertRaises(WireLogError) as raised:
                    client.query("* | count")
                self.assertEqual(raised.exception.status, 302)
            self.assertEqual(elsewhere.requests, [])

    def test_a_query_answer_is_whole_or_an_error(self) -> None:
        cut = b"HTTP/1.1 200 OK\r\nContent-Type: text/csv\r\nContent-Length: 100\r\n\r\na,b\n"
        with RawServer(cut, http("200 OK", b"x" * 2000), http("200 OK", b"a,b")) as server:
            client = self.client(server)
            with self.assertRaises(Exception):
                client.query("* | count")
            with mock.patch("wirelog.client._QUERY_ANSWER_MAX_BYTES", 1000):
                with self.assertRaisesRegex(WireLogError, "larger than 1000 bytes"):
                    client.query("* | count")
            self.assertEqual(client.query("* | count"), "a,b")

    def test_host_must_be_http(self) -> None:
        with self.assertRaisesRegex(ValueError, "http"):
            WireLog(api_key="k", host="file:///etc")

    def test_parse_retry_after_never_raises(self) -> None:
        for header in ["9" * 400, "9" * 5000, "Mon, 01 Jan 0001 00:00:00 -0000"]:
            self.assertGreaterEqual(parse_retry_after(header), 0.0)

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_sends_after_a_fork(self) -> None:
        # As with a web server that loads the app before it starts its workers.
        with RawServer() as server:
            client = WireLog("sk_test", server.url, flush_interval=60)
            client.track("parent")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                child = os.fork()
            if child == 0:
                client.track("child")
                client.close()
                os._exit(0)
            deadline = time.monotonic() + WAIT_S
            while "child" not in server.events() and time.monotonic() < deadline:
                time.sleep(0.01)
            os.waitpid(child, os.WNOHANG)
            client.close()
            self.assertEqual(sorted(server.events()), ["child", "parent"])

if __name__ == "__main__":
    unittest.main()
