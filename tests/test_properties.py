"""Property-based checks for bounded normalization and camera frames."""

from io import BytesIO

import pytest

from camera import MAX_CAMERA_PIXELS, read_ppm_frame
from domain import filament_color_group, progress_value

try:
    from hypothesis import given, strategies as st
except ImportError:
    pytest.skip("Hypothesis is not installed", allow_module_level=True)


@given(
    st.one_of(
        st.integers(min_value=-(10**1000), max_value=10**1000),
        st.floats(allow_nan=False, allow_infinity=True),
    )
)
def test_progress_is_always_bounded(value):
    normalized = progress_value(value)
    assert normalized is None or 0 <= normalized <= 100


@given(
    st.lists(
        st.one_of(
            st.tuples(st.integers(-1000, 1000), st.integers(-1000, 1000), st.integers(-1000, 1000)),
            st.tuples(st.integers(0, 255), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
            st.tuples(
                st.floats(allow_nan=True, allow_infinity=True),
                st.floats(allow_nan=True, allow_infinity=True),
                st.floats(allow_nan=True, allow_infinity=True),
            ),
            st.text(max_size=12),
        ),
        max_size=32,
    )
)
def test_filament_colors_are_rgb_bytes_or_discarded(colors):
    normalized = filament_color_group(colors)
    assert all(len(color) == 3 and all(0 <= channel <= 255 for channel in color) for color in normalized)


@given(
    st.integers(min_value=1, max_value=32),
    st.integers(min_value=1, max_value=32),
    st.data(),
)
def test_ppm_frame_round_trips_bounded_rgb_payload(width, height, data):
    size = width * height * 3
    payload = data.draw(st.binary(min_size=size, max_size=size))
    source = BytesIO(f"P6\n{width} {height}\n255\n".encode() + payload)

    frame = read_ppm_frame(source)

    assert frame == f"P6\n{width} {height}\n255\n".encode() + payload
    assert width * height <= MAX_CAMERA_PIXELS
