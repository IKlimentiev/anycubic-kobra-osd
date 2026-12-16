"""Optional Cloud WebRTC media bridge for the existing GTK PPM preview path.

Cloud signalling credentials and offer/answer messages are deliberately
provided by a caller. The installed Anycubic Cloud API does not expose a
confirmed camera-signalling contract, so this module only consumes a
WebRTC-compatible video track and never opens a Cloud camera session itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol


PREVIEW_WIDTH = 460
PREVIEW_HEIGHT = 259
MAX_MEDIA_PIXELS = 1920 * 1080
MAX_OFFER_SDP_BYTES = 256 * 1024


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
    """Convert an injected WebRTC video track to the GTK preview's PPM frames."""

    def __init__(self, track: VideoTrack, publish: Callable[[bytes], None]) -> None:
        self.track = track
        self.publish = publish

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
        resized = frame.reformat(width=PREVIEW_WIDTH, height=PREVIEW_HEIGHT, format="rgb24")
        payload = resized.to_ndarray(format="rgb24")
        expected = PREVIEW_WIDTH * PREVIEW_HEIGHT * 3
        if getattr(payload, "shape", None) != (PREVIEW_HEIGHT, PREVIEW_WIDTH, 3):
            raise ValueError("Cloud camera returned an unexpected RGB frame shape")
        data = payload.tobytes()
        if len(data) != expected:
            raise ValueError("Cloud camera returned an incomplete RGB frame")
        self.publish(f"P6\n{PREVIEW_WIDTH} {PREVIEW_HEIGHT}\n255\n".encode() + data)
