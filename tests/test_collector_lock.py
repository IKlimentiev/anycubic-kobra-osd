from __future__ import annotations

from pathlib import Path

from collector_lock import CollectorLock


def test_profile_lock_is_exclusive_until_owner_releases(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    first = CollectorLock("profile-one")
    second = CollectorLock("profile-one")
    other = CollectorLock("profile-two")

    assert first.acquire()
    assert not second.acquire()
    assert other.acquire()
    second.release()
    first.release()
    assert second.acquire()
    second.release()
    other.release()
