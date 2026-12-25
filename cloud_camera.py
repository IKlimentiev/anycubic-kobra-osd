"""Optional Agora/Kinesis Cloud video bridge for the GTK PPM preview path.

Camera-open credentials come from the already authenticated CloudMonitor.
This module adapts them to the optional signalling client and owns only the
WebRTC media connection; LAN camera capture remains in :mod:`camera`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import importlib
import logging
import threading
from typing import Any, Protocol
from uuid import uuid4

import aiohttp


PREVIEW_WIDTH = 460
PREVIEW_HEIGHT = 259
MAX_MEDIA_PIXELS = 1920 * 1080
MAX_OFFER_SDP_BYTES = 256 * 1024
CAMERA_TRACK_TIMEOUT = 20.0
CAMERA_STOP_POLL_SECONDS = 0.1

LOGGER = logging.getLogger(__name__)


class VideoTrack(Protocol):
    """Minimal subset implemented by ``aiortc.MediaStreamTrack``."""

    async def recv(self) -> Any: ...

    def stop(self) -> None: ...


class PeerConnection(Protocol):
    def on(self, event: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]: ...

    async def setRemoteDescription(self, description: Any) -> None: ...

    async def createAnswer(self) -> Any: ...

    async def setLocalDescription(self, description: Any) -> None: ...

    async def close(self) -> None: ...


class CloudCameraSession:
    """One negotiated peer; its answer is handed to an injected signal client."""

    def __init__(self, peer: PeerConnection, answer_sdp: str, video_track: asyncio.Future[VideoTrack]) -> None:
        self.peer = peer
        self.answer_sdp = answer_sdp
        self._video_track = video_track
        self._closed = False

    async def run(
        self,
        publish: Callable[[bytes], None],
        stop_event: asyncio.Event,
        *,
        track_timeout: float = 20.0,
    ) -> None:
        """Wait for the negotiated video track, then forward GTK-compatible frames."""
        if track_timeout <= 0:
            raise ValueError("Cloud camera track timeout must be positive")
        stopping = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                (self._video_track, stopping),
                timeout=track_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stopping in done:
                return
            if self._video_track not in done:
                raise TimeoutError("Cloud camera did not negotiate a video track")
            await CloudCameraStream(self._video_track.result(), publish).run(stop_event)
        finally:
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
            await self.close()

    async def close(self) -> None:
        """Close media and signalling resources; safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        if not self._video_track.done():
            self._video_track.cancel()
        elif not self._video_track.cancelled():
            self._video_track.result().stop()
        await self.peer.close()


async def create_cloud_camera_session(offer_sdp: str) -> CloudCameraSession:
    """Negotiate an injected Cloud offer and return the SDP answer to its caller.

    The caller sends ``session.answer_sdp`` through its own signalling client.
    No Cloud account, credentials, or camera-open operation is accessed here.
    """
    if not isinstance(offer_sdp, str) or not offer_sdp.strip():
        raise ValueError("Cloud camera offer must be non-empty SDP")
    if len(offer_sdp.encode("utf-8")) > MAX_OFFER_SDP_BYTES:
        raise ValueError("Cloud camera offer exceeds the SDP size limit")
    try:
        from aiortc import RTCSessionDescription, RTCPeerConnection
    except ImportError as exc:
        raise RuntimeError("Install the cloud-camera extra to negotiate WebRTC") from exc

    peer: PeerConnection = RTCPeerConnection()
    loop = asyncio.get_running_loop()
    video_track: asyncio.Future[VideoTrack] = loop.create_future()

    @peer.on("track")
    def on_track(track: VideoTrack) -> None:
        if getattr(track, "kind", None) != "video" or video_track.done():
            track.stop()
            return
        video_track.set_result(track)

    try:
        await peer.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
        answer = await peer.createAnswer()
        await peer.setLocalDescription(answer)
        local_description = getattr(peer, "localDescription", None)
        if local_description is None or not isinstance(local_description.sdp, str) or not local_description.sdp:
            raise RuntimeError("WebRTC did not produce an SDP answer")
    except BaseException:
        if video_track.done() and not video_track.cancelled():
            video_track.result().stop()
        elif not video_track.done():
            video_track.cancel()
        try:
            await peer.close()
        except Exception:
            pass
        raise
    return CloudCameraSession(peer, local_description.sdp, video_track)


class CloudCameraStream:
    """Convert an injected WebRTC video track to GTK PPM frames.

    ``max_output_size=None`` keeps the decoded source dimensions so GTK can
    apply its higher-quality preview scaling instead of shrinking in PyAV.
    """

    def __init__(
        self,
        track: VideoTrack,
        publish: Callable[[bytes], None],
        *,
        max_output_size: tuple[int, int] | None = (PREVIEW_WIDTH, PREVIEW_HEIGHT),
    ) -> None:
        self.track = track
        self.publish = publish
        self.max_output_size = max_output_size

    async def run(self, stop_event: asyncio.Event) -> None:
        """Forward frames until stopped; cancellation also releases the track."""
        receive: asyncio.Task[Any] | None = None
        stopping: asyncio.Task[bool] | None = None
        try:
            while not stop_event.is_set():
                receive = asyncio.create_task(self.track.recv())
                stopping = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    (receive, stopping),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if stopping in done:
                    return
                self._publish_frame(receive.result())
                receive = None
                stopping = None
        finally:
            remaining = [task for task in (receive, stopping) if task is not None and not task.done()]
            for task in remaining:
                task.cancel()
            if remaining:
                await asyncio.gather(*remaining, return_exceptions=True)
            self.track.stop()

    def _publish_frame(self, frame: Any) -> None:
        width, height = getattr(frame, "width", 0), getattr(frame, "height", 0)
        if width <= 0 or height <= 0 or width * height > MAX_MEDIA_PIXELS:
            raise ValueError("Cloud camera frame exceeds the media size limit")
        output_width, output_height = width, height
        if self.max_output_size is not None:
            max_width, max_height = self.max_output_size
            if max_width <= 0 or max_height <= 0:
                raise ValueError("Cloud camera output size must be positive")
            scale = min(1.0, max_width / width, max_height / height)
            output_width = max(1, round(width * scale))
            output_height = max(1, round(height * scale))
        resized = frame.reformat(width=output_width, height=output_height, format="rgb24")
        payload = resized.to_ndarray(format="rgb24")
        expected = output_width * output_height * 3
        if getattr(payload, "shape", None) != (output_height, output_width, 3):
            raise ValueError("Cloud camera returned an unexpected RGB frame shape")
        data = payload.tobytes()
        if len(data) != expected:
            raise ValueError("Cloud camera returned an incomplete RGB frame")
        self.publish(f"P6\n{output_width} {output_height}\n255\n".encode() + data)


def _as_agora_credentials(credentials: Any, model: Any) -> Any | None:
    """Adapt the installed Anycubic SDK's short-lived Agora credentials."""
    if not all(hasattr(credentials, name) for name in ("appid", "channel", "rtc_token", "client_uid")):
        return None
    return model(
        app_id=credentials.appid,
        channel=credentials.channel,
        rtc_token=credentials.rtc_token,
        client_uid=credentials.client_uid,
        publisher_uid=getattr(credentials, "device_uid", None),
        encryption_mode=getattr(credentials, "encryption_mode", None),
        encryption_key=getattr(credentials, "encryption_key", None),
        encryption_kdf_salt=getattr(credentials, "encryption_kdf_salt", None),
        event_id=getattr(credentials, "event_id", None),
        msgid=getattr(credentials, "msg_id", None),
    )


def _as_kinesis_credentials(credentials: Any, model: Any) -> tuple[Any, str] | None:
    """Adapt temporary AWS credentials and retain the channel as a separate value."""
    required = ("region", "access_key_id", "secret_access_key", "session_token", "channel_name")
    if not all(hasattr(credentials, name) for name in required) or not credentials.channel_name:
        return None
    return (
        model(
            region=credentials.region,
            access_key_id=credentials.access_key_id,
            secret_access_key=credentials.secret_access_key,
            session_token=credentials.session_token,
            expiration=getattr(credentials, "expiration", None),
        ),
        str(credentials.channel_name),
    )


async def _wait_for_video_track(
    track_future: asyncio.Future[VideoTrack], stop_event: asyncio.Event
) -> VideoTrack | None:
    """Wait for the negotiated video track, the user stopping, or a bounded timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CAMERA_TRACK_TIMEOUT
    while not track_future.done():
        if stop_event.is_set():
            return None
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError("Cloud camera did not publish a video track")
        try:
            return await asyncio.wait_for(
                asyncio.shield(track_future), timeout=min(remaining, CAMERA_STOP_POLL_SECONDS)
            )
        except TimeoutError:
            continue
    return track_future.result()


async def _apply_remote_candidate(peer: Any, candidate: Any, candidate_type: Any) -> None:
    """Convert one Kinesis signalling candidate to aiortc's representation."""
    sdp = candidate.candidate.removeprefix("candidate:")
    remote = candidate_type.from_sdp(sdp)
    remote.sdpMid = candidate.sdp_mid
    remote.sdpMLineIndex = candidate.sdp_mline_index
    await peer.addIceCandidate(remote)


async def _run_agora_viewer(
    credentials: Any,
    publish: Callable[[bytes], None],
    stop_event: threading.Event,
) -> None:
    from aiortc import RTCPeerConnection, RTCSessionDescription
    from anycubic_cloud_client import AgoraCameraSession

    peer = RTCPeerConnection()
    loop = asyncio.get_running_loop()
    track_future: asyncio.Future[VideoTrack] = loop.create_future()
    camera_stop = asyncio.Event()
    signal: Any | None = None
    try:
        peer.addTransceiver("video", direction="recvonly")

        @peer.on("track")
        def on_track(track: VideoTrack) -> None:
            if getattr(track, "kind", None) != "video" or track_future.done():
                track.stop()
                return
            track_future.set_result(track)

        offer = await peer.createOffer()
        await peer.setLocalDescription(offer)
        local_description = getattr(peer, "localDescription", None)
        if local_description is None or not isinstance(local_description.sdp, str) or not local_description.sdp:
            raise RuntimeError("WebRTC did not produce a Cloud camera offer")

        timeout = aiohttp.ClientTimeout(total=30, sock_connect=15)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            signal = AgoraCameraSession(http, credentials, on_close=lambda _reason: camera_stop.set())
            join = asyncio.create_task(signal.answer(local_description.sdp, uuid4().hex))
            stopping = asyncio.create_task(_watch_thread_stop(stop_event, camera_stop))
            try:
                done, _ = await asyncio.wait((join, stopping), return_when=asyncio.FIRST_COMPLETED)
                if stopping in done:
                    join.cancel()
                    await asyncio.gather(join, return_exceptions=True)
                    return
                answer_sdp = join.result()
            finally:
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)

            await peer.setRemoteDescription(RTCSessionDescription(sdp=answer_sdp, type="answer"))
            track = await _wait_for_video_track(track_future, camera_stop)
            if track is not None:
                await CloudCameraStream(track, publish, max_output_size=None).run(camera_stop)
    finally:
        camera_stop.set()
        try:
            if signal is not None:
                await signal.close()
        finally:
            try:
                if not track_future.done():
                    track_future.cancel()
                elif not track_future.cancelled():
                    track_future.result().stop()
            finally:
                await peer.close()


async def _run_kinesis_viewer(
    credentials: Any,
    channel_name: str,
    publish: Callable[[bytes], None],
    stop_event: threading.Event,
) -> None:
    from aiortc import RTCPeerConnection, RTCIceCandidate, RTCSessionDescription
    from anycubic_cloud_client import KinesisViewerSession

    peer = RTCPeerConnection()
    loop = asyncio.get_running_loop()
    answer_future: asyncio.Future[str] = loop.create_future()
    pending_candidates: list[Any] = []
    candidate_tasks: set[asyncio.Task[None]] = set()
    remote_ready = False
    camera_stop = asyncio.Event()
    track_future: asyncio.Future[VideoTrack] = loop.create_future()
    answer_waiter: asyncio.Task[str] | None = None

    def on_answer(sdp: str) -> None:
        if not answer_future.done():
            answer_future.set_result(sdp)

    async def add_candidate(candidate: Any) -> None:
        try:
            await _apply_remote_candidate(peer, candidate, RTCIceCandidate)
        except Exception:
            camera_stop.set()
            LOGGER.info("Cloud Kinesis camera candidate was rejected")

    def on_candidate(candidate: Any) -> None:
        if not remote_ready:
            pending_candidates.append(candidate)
        else:
            task = asyncio.create_task(add_candidate(candidate))
            candidate_tasks.add(task)
            task.add_done_callback(candidate_tasks.discard)

    def on_error(_message: str) -> None:
        if not answer_future.done():
            answer_future.set_exception(RuntimeError("Cloud Kinesis signalling failed"))
        camera_stop.set()

    signal: Any | None = None
    try:
        peer.addTransceiver("video", direction="recvonly")

        @peer.on("track")
        def on_track(track: VideoTrack) -> None:
            if getattr(track, "kind", None) != "video" or track_future.done():
                track.stop()
                return
            track_future.set_result(track)

        offer = await peer.createOffer()
        await peer.setLocalDescription(offer)
        local_description = getattr(peer, "localDescription", None)
        if local_description is None or not isinstance(local_description.sdp, str) or not local_description.sdp:
            raise RuntimeError("WebRTC did not produce a Cloud camera offer")

        timeout = aiohttp.ClientTimeout(total=30, sock_connect=15)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            signal = KinesisViewerSession(
                http,
                credentials,
                channel_name,
                on_answer=on_answer,
                on_candidate=on_candidate,
                on_error=on_error,
                on_close=lambda _reason: camera_stop.set(),
            )
            stopping = asyncio.create_task(_watch_thread_stop(stop_event, camera_stop))
            start = asyncio.create_task(signal.start(local_description.sdp))
            try:
                done, _ = await asyncio.wait(
                    (start, stopping),
                    timeout=30,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stopping in done:
                    start.cancel()
                    await asyncio.gather(start, return_exceptions=True)
                    return
                if start not in done:
                    start.cancel()
                    await asyncio.gather(start, return_exceptions=True)
                    raise TimeoutError("Kinesis camera signalling did not open in time")
                start.result()
                answer_waiter = asyncio.create_task(_wait_for_answer(answer_future))
                done, _ = await asyncio.wait(
                    (answer_waiter, stopping),
                    timeout=30,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stopping in done:
                    if answer_waiter.done() and not answer_waiter.cancelled():
                        answer_waiter.exception()
                    return
                if answer_waiter not in done:
                    raise TimeoutError("Kinesis camera signalling did not return an answer")
                answer_sdp = answer_waiter.result()
            finally:
                if not start.done():
                    start.cancel()
                    await asyncio.gather(start, return_exceptions=True)
                if answer_waiter is not None and not answer_waiter.done():
                    answer_waiter.cancel()
                    await asyncio.gather(answer_waiter, return_exceptions=True)
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)

            await peer.setRemoteDescription(RTCSessionDescription(sdp=answer_sdp, type="answer"))
            remote_ready = True
            for candidate in pending_candidates:
                await add_candidate(candidate)
            track = await _wait_for_video_track(track_future, camera_stop)
            if track is not None:
                await CloudCameraStream(track, publish, max_output_size=None).run(camera_stop)
    finally:
        camera_stop.set()
        try:
            if signal is not None:
                await signal.close()
        finally:
            for task in tuple(candidate_tasks):
                task.cancel()
            if candidate_tasks:
                await asyncio.gather(*candidate_tasks, return_exceptions=True)
            if not answer_future.done():
                answer_future.cancel()
            try:
                if not track_future.done():
                    track_future.cancel()
                elif not track_future.cancelled():
                    track_future.result().stop()
            finally:
                await peer.close()


async def _watch_thread_stop(stop_event: threading.Event, async_stop: asyncio.Event) -> None:
    while not stop_event.is_set() and not async_stop.is_set():
        await asyncio.sleep(CAMERA_STOP_POLL_SECONDS)
    async_stop.set()


async def _wait_for_answer(answer_future: asyncio.Future[str]) -> str:
    """Turn an SDK callback future into a task for structured wait handling."""
    return await answer_future


async def run_cloud_camera_viewer(
    cloud_credentials: Any,
    publish: Callable[[bytes], None],
    stop_event: threading.Event,
) -> None:
    """Open an Agora or Kinesis Cloud camera and forward decoded frames to GTK."""
    from anycubic_cloud_client import CameraCredentials, KinesisCredentials

    agora_credentials = _as_agora_credentials(cloud_credentials, CameraCredentials)
    if agora_credentials is not None:
        await _run_agora_viewer(agora_credentials, publish, stop_event)
        return
    kinesis = _as_kinesis_credentials(cloud_credentials, KinesisCredentials)
    if kinesis is not None:
        kinesis_credentials, channel_name = kinesis
        await _run_kinesis_viewer(kinesis_credentials, channel_name, publish, stop_event)
        return
    raise RuntimeError("Anycubic Cloud returned no supported camera credentials")


class CloudCameraWorker:
    """Thread adapter that uses the active CloudMonitor session for camera auth."""

    def __init__(
        self,
        credential_provider: Callable[[threading.Event], Any | None],
        publish: Callable[[bytes], None],
        stop_event: threading.Event,
    ) -> None:
        self.credential_provider = credential_provider
        self.publish = publish
        self.stop_event = stop_event
        self.metrics: Any | None = None
        self.last_error: Exception | None = None

    def run(self) -> None:
        try:
            importlib.import_module("aiortc")
            importlib.import_module("anycubic_cloud_client")
        except (ImportError, OSError) as exc:
            self.last_error = RuntimeError("Install the cloud-camera extra to play Cloud video")
            LOGGER.warning("Cloud camera extra is unavailable (%s)", type(exc).__name__)
            if self.metrics is not None:
                self.metrics.record_camera_error()
            return
        retry_delay = 2.0
        while not self.stop_event.is_set():
            try:
                credentials = self.credential_provider(self.stop_event)
                if self.stop_event.is_set():
                    return
                if credentials is None:
                    raise RuntimeError("Cloud camera credentials were not returned by the printer")
                asyncio.run(run_cloud_camera_viewer(credentials, self._publish_frame, self.stop_event))
                if self.stop_event.is_set():
                    return
                retry_delay = 2.0
                raise RuntimeError("Cloud camera session ended")
            except Exception as exc:
                if self.stop_event.is_set():
                    return
                self.last_error = exc
                LOGGER.warning("Cloud camera session ended (%s)", type(exc).__name__)
                if self.metrics is not None:
                    self.metrics.record_camera_error()
                if self.stop_event.wait(retry_delay):
                    return
                retry_delay = min(30.0, retry_delay * 2)

    def _publish_frame(self, frame: bytes) -> None:
        self.last_error = None
        self.publish(frame)

    def stop(self) -> None:
        self.stop_event.set()
