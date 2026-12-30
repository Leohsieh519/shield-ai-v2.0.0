"""被擋的圖片的加密檔案（#691）。"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from shield_ai.storage import blocked_images
from shield_ai.storage.blocked_images import KEEP, BlockedImages

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
KEY = b"k" * 32


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


async def test_saved_encrypted_and_deleted(tmp_path: Path) -> None:
    images = BlockedImages(tmp_path / "new", master_key=KEY, clock=Clock())
    assert await images.load(1) is None and not images.has(1)
    await images.save(1, 7, "image/png", b"PNG\nsecret")
    await images.save(11, 77, "image/gif", b"gif")
    assert await images.load(1) == ("image/png", b"PNG\nsecret")
    assert all(b"secret" not in path.read_bytes() for path in (tmp_path / "new").iterdir())
    images.delete(1)
    assert not images.has(1) and images.has(11)
    images.forget_user(7)
    assert images.has(11)  # 只刪這個人的
    images.forget_user(77)
    assert not images.has(11)


async def test_renamed_file_cannot_be_opened(tmp_path: Path) -> None:
    images = BlockedImages(tmp_path, master_key=KEY, clock=Clock())
    await images.save(1, 7, "image/png", b"x")
    (tmp_path / "1-7").rename(tmp_path / "2-7")
    with pytest.raises(InvalidTag):
        await images.load(2)


async def test_expires_and_stays_under_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    images = BlockedImages(tmp_path, master_key=KEY, clock=clock)
    monkeypatch.setattr(blocked_images, "MAX_TOTAL_BYTES", 250)
    for event_id in (1, 2, 3):
        clock.now += timedelta(hours=1)
        await images.save(event_id, 7, "image/png", b"x" * 60)
    assert [images.has(n) for n in (1, 2, 3)] == [False, True, True]  # 先刪最舊的
    clock.now += KEEP - timedelta(minutes=30)
    assert await images.load(2) is None and await images.load(3) is not None
    images.purge()
    assert names(tmp_path) == ["3-7"]
