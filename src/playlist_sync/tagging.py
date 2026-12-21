"""MP3 ID3 tag reading/writing (mutagen) and square cover art cropping (Pillow)."""

from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TXXX
from mutagen.mp3 import MP3
from PIL import Image

from playlist_sync.cleaning import normalize_genres

logger = logging.getLogger("playlist_sync.tagging")


def read_mp3_info(filepath: Path) -> dict[str, Any]:
    """Read duration, standard ID3 fields, cover art presence, and custom tracking tags."""
    info: dict[str, Any] = {
        "duration_sec": None,
        "title": None,
        "artist": None,
        "album": None,
        "genres": [],
        "release_year": None,
        "has_art": False,
        "youtube_id": None,
        "source": None,
    }
    try:
        audio = MP3(filepath)
        info["duration_sec"] = float(audio.info.length) if audio.info else None
    except Exception as exc:
        logger.debug("Failed to read MP3 info from %s: %s", filepath, exc)
        return info

    tags = audio.tags
    if not tags:
        return info

    def _first_text(frame_id: str) -> Optional[str]:
        frame = tags.get(frame_id)
        if frame and getattr(frame, "text", None):
            val = str(frame.text[0]).strip()
            return val or None
        return None

    info["title"] = _first_text("TIT2")
    info["artist"] = _first_text("TPE1")
    info["album"] = _first_text("TALB")
    genre_frame = tags.get("TCON")
    if genre_frame and getattr(genre_frame, "text", None):
        info["genres"] = normalize_genres(genre_frame.text)

    year_raw = _first_text("TDRC")
    if year_raw and len(year_raw) >= 4 and year_raw[:4].isdigit():
        info["release_year"] = int(year_raw[:4])

    info["has_art"] = any(k.startswith("APIC") for k in tags.keys())

    for key, frame in tags.items():
        if key.startswith("TXXX:") and getattr(frame, "text", None):
            desc = (getattr(frame, "desc", "") or "").lower()
            val = str(frame.text[0]).strip()
            if desc == "youtube_id" and val:
                info["youtube_id"] = val
            elif desc == "source" and val:
                info["source"] = val

    return info


def _trim_letterbox_bars(rgb: Image.Image) -> Image.Image:
    """Strip symmetric near-black top/bottom letterbox bars from 4:3 thumbnails (e.g. YouTube hqdefault)."""
    w, h = rgb.size
    if h < 40 or w <= h or (w / h) >= 1.6:
        return rgb

    step = max(1, w // 32)
    xs = range(0, w, step)

    def _is_black_row(y: int) -> bool:
        return all(max(rgb.getpixel((x, y))) <= 18 for x in xs)

    top_bar = 0
    while top_bar < h // 2 and _is_black_row(top_bar):
        top_bar += 1

    bot_bar = 0
    while bot_bar < h // 2 and _is_black_row(h - 1 - bot_bar):
        bot_bar += 1

    min_bar = max(4, int(h * 0.08))
    max_asym = max(4, int(h * 0.04))
    new_h = h - top_bar - bot_bar
    if (
        top_bar >= min_bar
        and bot_bar >= min_bar
        and abs(top_bar - bot_bar) <= max_asym
        and new_h >= int(h * 0.50)
    ):
        return rgb.crop((0, top_bar, w, h - bot_bar))
    return rgb


def crop_thumbnail_square(image_bytes: bytes, max_size: int = 800) -> Optional[bytes]:
    """Center-crop an image (e.g., 16:9 or letterboxed 4:3 YouTube thumbnail) to a 1:1 square JPEG."""
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            rgb = _trim_letterbox_bars(img.convert("RGB"))
            w, h = rgb.size
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            cropped = rgb.crop((left, top, left + side, top + side))
            if side > max_size:
                cropped = cropped.resize((max_size, max_size), Image.Resampling.LANCZOS)
            out = BytesIO()
            cropped.save(out, format="JPEG", quality=90, optimize=True)
            return out.getvalue()
    except Exception as exc:
        logger.warning("Failed to process cover art image: %s", exc)
        return None


def write_mp3_tags(
    filepath: Path,
    *,
    title: Optional[str] = None,
    artist: Optional[str] = None,
    album: Optional[str] = None,
    genres: Optional[list[str]] = None,
    release_year: Optional[int] = None,
    cover_bytes: Optional[bytes] = None,
    youtube_id: Optional[str] = None,
    source: Optional[str] = None,
    clear_blank_standard: bool = False,
) -> None:
    """Write ID3v2.4 metadata and tracking frames onto an MP3 file."""
    audio = MP3(filepath)
    if audio.tags is None:
        audio.add_tags()
    tags: ID3 = audio.tags  # type: ignore[assignment]

    def _set_or_clear(frame_id: str, frame_cls: Any, value: Optional[str]) -> None:
        if value is not None:
            cleaned = value.strip()
            if cleaned:
                tags.delall(frame_id)
                tags.add(frame_cls(encoding=3, text=[cleaned]))
            elif clear_blank_standard:
                tags.delall(frame_id)

    _set_or_clear("TIT2", TIT2, title)
    _set_or_clear("TPE1", TPE1, artist)
    _set_or_clear("TALB", TALB, album)
    if genres is not None:
        cleaned_genres = normalize_genres(genres)
        if cleaned_genres:
            tags.delall("TCON")
            tags.add(TCON(encoding=3, text=cleaned_genres))
        elif clear_blank_standard:
            tags.delall("TCON")

    if release_year is not None:
        tags.delall("TDRC")
        tags.add(TDRC(encoding=3, text=[str(release_year)]))
    elif clear_blank_standard:
        tags.delall("TDRC")

    if cover_bytes:
        tags.delall("APIC")
        tags.add(
            APIC(
                encoding=3,
                mime="image/jpeg",
                type=3,
                desc="Cover",
                data=cover_bytes,
            )
        )

    if youtube_id is not None:
        tags.delall("TXXX:youtube_id")
        if youtube_id:
            tags.add(TXXX(encoding=3, desc="youtube_id", text=[youtube_id]))

    if source is not None:
        tags.delall("TXXX:source")
        if source:
            tags.add(TXXX(encoding=3, desc="source", text=[source]))

    audio.save()
