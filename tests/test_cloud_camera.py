import asyncio
from contextlib import suppress

from cloud_camera import CloudCameraStream, PREVIEW_HEIGHT, PREVIEW_WIDTH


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
