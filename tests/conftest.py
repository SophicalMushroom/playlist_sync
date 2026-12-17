"""Shared test fixtures: synthetic valid MP3 generator, isolated config dir, and temp library."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Callable

import pytest
from PIL import Image

from playlist_sync.db import LibraryDB

# Valid MPEG-1 Layer III 128kbps 44100Hz frame (417 bytes, ~26.122ms per frame)
_MP3_FRAME = b"\xff\xfb\x90\x00" + (b"\x00" * 413)


def make_mp3_bytes(frames: int = 120) -> bytes:
    """Return minimal valid MP3 bytes (~3.1s for 120 frames) parseable by mutagen."""
    return _MP3_FRAME * frames


def make_jpeg_bytes(width: int = 320, height: int = 180, color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def isolate_app_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Prevent tests from reading or writing the user's real default library pointer."""
    app_dir = tmp_path / "_app_config"
    monkeypatch.setattr("playlist_sync.config.typer.get_app_dir", lambda _name: str(app_dir))
    monkeypatch.delenv("PLAYLIST_SYNC_LIBRARY", raising=False)
    return app_dir


@pytest.fixture
def make_mp3(tmp_path: Path) -> Callable[[Path, int], Path]:
    def _create(path: Path, frames: int = 120) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(make_mp3_bytes(frames=frames))
        return path

    return _create


@pytest.fixture
def lib_dir(tmp_path: Path) -> Path:
    d = tmp_path / "Songs"
    d.mkdir()
    return d


@pytest.fixture
def db(lib_dir: Path) -> LibraryDB:
    instance = LibraryDB.init_new(lib_dir, "https://www.youtube.com/playlist?list=PLTEST")
    yield instance
    instance.close()
