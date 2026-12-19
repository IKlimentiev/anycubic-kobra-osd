from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
import threading
import time
import unittest
from unittest.mock import patch

from ntfy_push import NtfyPublisher


class NtfyPublisherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.received: Queue[tuple[dict[str, str], bytes]] = Queue()

        received = self.received

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                received.put(({key: value for key, value in self.headers.items()}, self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"test-id"}')

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def publisher(self, **kwargs: object) -> NtfyPublisher:
        options = {"min_interval_seconds": 0, "allow_insecure_loopback": True}
        options.update(kwargs)
        return NtfyPublisher(
            self.base_url,
            "private_topic_123",
            **options,
        )

    def test_selected_event_posts_with_bearer_auth_and_redacts_job_by_default(self) -> None:
        publisher = self.publisher(token="secret-token")
        try:
            self.assertTrue(publisher.enqueue("printing", "Печать началась", job="private project"))
            headers, body = self.received.get(timeout=2)
            self.assertEqual(body.decode(), "Печать началась")
            self.assertEqual(headers["Authorization"], "Bearer secret-token")
            self.assertEqual(headers["Title"], "Kobra S1 OSD")
        finally:
            publisher.close()

    def test_job_name_is_sent_only_when_explicitly_enabled(self) -> None:
        publisher = self.publisher(include_job_name=True)
        try:
            self.assertTrue(publisher.enqueue("paused", "Paused", job="Sample job"))
            _headers, body = self.received.get(timeout=2)
            self.assertEqual(body, b"Paused \xc2\xb7 Sample job")
        finally:
            publisher.close()

    def test_unknown_events_are_dropped_and_frequency_is_bounded(self) -> None:
        publisher = self.publisher(min_interval_seconds=60)
        try:
            self.assertFalse(publisher.enqueue("connection_lost", "Offline"))
            self.assertTrue(publisher.enqueue("finished", "Finished"))
            self.assertFalse(publisher.enqueue("failed", "Failed"))
            self.received.get(timeout=2)
            self.assertTrue(self.received.empty())
        finally:
            publisher.close()

    def test_transport_failure_is_not_retried(self) -> None:
        publisher = self.publisher(timeout_seconds=0.5)
        try:
            with patch.object(publisher, "_post", side_effect=RuntimeError("offline")) as post:
                self.assertTrue(publisher.enqueue("failed", "Print error"))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not post.called:
                    time.sleep(0.01)
                self.assertEqual(post.call_count, 1)
        finally:
            publisher.close()

    def test_close_drops_queued_events_and_stops_future_sends(self) -> None:
        publisher = self.publisher()
        release = threading.Event()
        started = threading.Event()
        sends = []

        async def hold_first_send(_message) -> None:
            sends.append("started")
            started.set()
            await asyncio.to_thread(release.wait)

        with patch.object(publisher, "_post", side_effect=hold_first_send):
            self.assertTrue(publisher.enqueue("printing", "Printing"))
            self.assertTrue(started.wait(timeout=1))
            self.assertTrue(publisher.enqueue("paused", "Paused"))
            publisher.close(timeout=0.01)
            release.set()
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and publisher._thread.is_alive():
                time.sleep(0.01)
        self.assertEqual(sends, ["started"])
        self.assertFalse(publisher.enqueue("failed", "Failed"))

    def test_transport_rejects_plain_http_remote_hosts_and_invalid_topics(self) -> None:
        with self.assertRaises(ValueError):
            NtfyPublisher("http://ntfy.example.com", "topic")
        with self.assertRaises(ValueError):
            NtfyPublisher("https://user:pass@ntfy.example.com", "topic")
        with self.assertRaises(ValueError):
            NtfyPublisher("https://ntfy.example.com?token=leak", "topic")
        with self.assertRaises(ValueError):
            NtfyPublisher("https://ntfy.example.com", "private topic")


if __name__ == "__main__":
    unittest.main()
