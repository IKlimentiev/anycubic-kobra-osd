import asyncio
from contextlib import suppress
import sys
import types
from unittest.mock import patch

from cloud_camera import (
    CloudCameraStream,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    create_cloud_camera_session,
)


class FakeRgbArray:
    shape = (PREVIEW_HEIGHT, PREVIEW_WIDTH, 3)

    def tobytes(self):
        return bytes(PREVIEW_WIDTH * PREVIEW_HEIGHT * 3)


class FakeFrame:
    width = 1280
    height = 720

    def reformat(self, *, width, height, format):
        assert (width, height, format) == (PREVIEW_WIDTH, PREVIEW_HEIGHT, "rgb24")
        return self

    def to_ndarray(self, *, format):
        assert format == "rgb24"
        return FakeRgbArray()


class FakeTrack:
    kind = "video"

    def __init__(self):
        self.stopped = False
        self.frames = 0

    async def recv(self):
        self.frames += 1
        if self.frames > 1:
            await asyncio.Future()
        return FakeFrame()

    def stop(self):
        self.stopped = True


class FakePeerConnection:
    def __init__(self):
        self.track_handler = None
        self.localDescription = None
        self.remote_description = None
        self.closed = False
        self.track = FakeTrack()

    def on(self, event):
        assert event == "track"

        def register(handler):
            self.track_handler = handler
            return handler

        return register

    async def setRemoteDescription(self, description):
        self.remote_description = description

    async def createAnswer(self):
        return types.SimpleNamespace(sdp="answer-sdp", type="answer")

    async def setLocalDescription(self, description):
        self.localDescription = description
        self.track_handler(self.track)

    async def close(self):
        self.closed = True


def test_cloud_video_track_uses_the_existing_ppm_preview_contract():
    async def exercise():
        track = FakeTrack()
        frames = []
        stop_event = asyncio.Event()
        stream = CloudCameraStream(track, frames.append)

        task = asyncio.create_task(stream.run(stop_event))
        while not frames:
            await asyncio.sleep(0)
        stop_event.set()
        await asyncio.wait_for(task, timeout=1)
        return track, frames

    track, frames = asyncio.run(exercise())

    header = f"P6\n{PREVIEW_WIDTH} {PREVIEW_HEIGHT}\n255\n".encode()
    assert frames[0].startswith(header)
    assert len(frames[0]) == len(header) + PREVIEW_WIDTH * PREVIEW_HEIGHT * 3
    assert track.stopped


def test_cloud_video_track_stops_when_the_consumer_is_cancelled():
    async def exercise():
        track = FakeTrack()
        stream = CloudCameraStream(track, lambda _frame: None)
        task = asyncio.create_task(stream.run(asyncio.Event()))
        await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
        return track

    assert asyncio.run(exercise()).stopped


def test_cloud_offer_is_negotiated_without_calling_a_signalling_provider():
    async def exercise():
        connection = FakePeerConnection()
        aiortc = types.ModuleType("aiortc")
        aiortc.RTCPeerConnection = lambda: connection
        aiortc.RTCSessionDescription = lambda *, sdp, type: types.SimpleNamespace(sdp=sdp, type=type)
        stop_event = asyncio.Event()
        frames = []

        with patch.dict(sys.modules, {"aiortc": aiortc}):
            session = await create_cloud_camera_session("offer-sdp")
            assert session.answer_sdp == "answer-sdp"
            task = asyncio.create_task(session.run(frames.append, stop_event))
            while not frames:
                await asyncio.sleep(0)
            stop_event.set()
            await asyncio.wait_for(task, timeout=1)

        return connection, frames

    connection, frames = asyncio.run(exercise())
    assert connection.remote_description.sdp == "offer-sdp"
    assert connection.remote_description.type == "offer"
    assert frames[0].startswith(f"P6\n{PREVIEW_WIDTH} {PREVIEW_HEIGHT}\n255\n".encode())
    assert connection.closed
    assert connection.track.stopped
