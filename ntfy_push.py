"""Bounded, opt-in ntfy publishing isolated from the GTK thread."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from queue import Empty, Full, Queue
import re
import threading
import time
from urllib.parse import urlsplit

import aiohttp


LOGGER = logging.getLogger(__name__)
_TOPIC_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_EVENT_PHASES = {
    "printing",
    "paused",
    "resumed",
    "finished",
    "cancelled",
    "failed",
    "long_pause",
    "stale_telemetry",
    "temperature_deviation",
}


@dataclass(frozen=True)
class _Message:
    title: str
    body: str


class NtfyPublisher:
    """Publish selected printer events using a bounded single-worker queue."""

    def __init__(
        self,
        server_url: str,
        topic: str,
        *,
        token: str = "",
        include_job_name: bool = False,
        timeout_seconds: float = 5.0,
        min_interval_seconds: float = 10.0,
        queue_size: int = 32,
        allow_insecure_loopback: bool = False,
    ) -> None:
        self.server_url = self._validate_server_url(server_url, allow_insecure_loopback=allow_insecure_loopback)
        if not _TOPIC_PATTERN.fullmatch(topic):
            raise ValueError("ntfy topic must use 1–64 letters, digits, underscores, or hyphens")
        if len(token) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in token):
            raise ValueError("invalid ntfy access token")
        self.topic_url = f"{self.server_url}/{topic}"
        self.token = token.strip()
        self.include_job_name = bool(include_job_name)
        self.timeout_seconds = max(0.1, min(float(timeout_seconds), 15.0))
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._queue: Queue[_Message | None] = Queue(maxsize=max(1, min(queue_size, 64)))
        self._lock = threading.Lock()
        self._last_enqueued_at = float("-inf")
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="ntfy-publisher", daemon=True)
        self._thread.start()

    @staticmethod
    def _validate_server_url(server_url: str, *, allow_insecure_loopback: bool) -> str:
        value = server_url.strip().rstrip("/")
        parsed = urlsplit(value)
        secure = parsed.scheme == "https"
        test_loopback = (
            allow_insecure_loopback and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        )
        if (
            not (secure or test_loopback)
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(ord(char) < 32 for char in value)
        ):
            raise ValueError("ntfy server must be an HTTPS URL without embedded credentials or query values")
        return value

    def enqueue(self, phase: str, title: str, *, job: str = "") -> bool:
        """Queue one selected event; private job details are opt-in."""
        if phase not in _EVENT_PHASES:
            return False
        normalized_title = " ".join(str(title).split())[:128]
        if not normalized_title:
            return False
        if self.include_job_name:
            job_name = " ".join(str(job).split())[:120] if job and job != "—" else ""
            body = f"{normalized_title} · {job_name}" if job_name else normalized_title
        else:
            # Do not forward event details that may contain a project name or ID.
            body = normalized_title
        message = _Message("Kobra S1 OSD", body[:512])
        with self._lock:
            if self._closed:
                return False
            moment = time.monotonic()
            if moment - self._last_enqueued_at < self.min_interval_seconds:
                return False
            try:
                self._queue.put_nowait(message)
            except Full:
                return False
            self._last_enqueued_at = moment
        return True

    def _run(self) -> None:
        while True:
            try:
                message = self._queue.get(timeout=0.25)
            except Empty:
                with self._lock:
                    if self._closed:
                        return
                continue
            if message is None:
                return
            try:
                asyncio.run(self._post(message))
            except Exception as exc:
                # Do not log request URL, response body, token, or printer data.
                LOGGER.debug("ntfy publish failed (%s)", type(exc).__name__)

    async def _post(self, message: _Message) -> None:
        headers = {"Title": message.title, "Content-Type": "text/plain; charset=utf-8"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                self.topic_url,
                data=message.body.encode("utf-8"),
                headers=headers,
                allow_redirects=False,
            ) as response:
                if response.status < 200 or response.status >= 300:
                    raise RuntimeError(f"ntfy returned HTTP {response.status}")

    def close(self, *, timeout: float = 1.0) -> None:
        """Stop accepting messages, drop queued work, and join the bounded worker."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            while True:
                try:
                    self._queue.get_nowait()
                except Empty:
                    break
            try:
                self._queue.put_nowait(None)
            except Full:
                pass
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=max(0.0, timeout))
