"""Wrappers around yt-dlp for playlist fetching, metadata extraction, and MP3 downloads."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from playlist_sync.cleaning import normalize_genres

logger = logging.getLogger("playlist_sync.youtube")


def _ytdlp_cmd() -> list[str]:
    """Return the command prefix to invoke yt-dlp reliably across platforms/venvs."""
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        exe = shutil.which("yt-dlp")
        if exe:
            return [exe]
        raise RuntimeError(
            "yt-dlp is not installed in the active Python environment and 'yt-dlp' was not found on PATH."
        )


def _cookie_args(cookies_browser: Optional[str]) -> list[str]:
    if not cookies_browser:
        return []
    val = cookies_browser.strip()
    if not val or val.lower() == "none":
        return []
    path = Path(val)
    if path.exists() and path.is_file():
        return ["--cookies", str(path)]
    return ["--cookies-from-browser", val]


def _pick_thumbnail(info: dict[str, Any]) -> Optional[str]:
    thumb = info.get("thumbnail")
    if thumb:
        return str(thumb)
    thumbs = info.get("thumbnails") or []
    for item in reversed(thumbs):
        if item.get("url"):
            return str(item["url"])
    return None


def _parse_release_year(info: dict[str, Any]) -> Optional[int]:
    if info.get("release_year"):
        try:
            return int(info["release_year"])
        except (TypeError, ValueError):
            pass
    for field in ("release_date", "upload_date"):
        val = str(info.get(field) or "")
        if len(val) >= 4 and val[:4].isdigit():
            return int(val[:4])
    return None


def fetch_playlist(url: str, cookies_browser: Optional[str] = "firefox") -> list[dict[str, Any]]:
    """Retrieve all non-deleted entries from a YouTube playlist via yt-dlp."""
    cmd = [
        *_ytdlp_cmd(),
        "--flat-playlist",
        "-J",
        *_cookie_args(cookies_browser),
        url,
    ]
    logger.debug("Running playlist fetch: %s", " ".join(cmd))
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        err = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"Failed to fetch playlist from YouTube: {err}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"yt-dlp returned invalid JSON for playlist: {exc}") from exc

    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in data.get("entries") or []:
        if not isinstance(item, dict):
            continue
        vid_id = item.get("id")
        title = (item.get("title") or "").strip()
        if not vid_id or title in ("[Deleted video]", "[Private video]"):
            continue
        if vid_id in seen_ids:
            logger.debug("Skipping duplicate playlist entry: %s", vid_id)
            continue
        seen_ids.add(vid_id)
        entries.append(
            {
                "id": vid_id,
                "title": title,
                "duration": item.get("duration"),
                "uploader": item.get("uploader") or item.get("channel"),
            }
        )

    logger.info("Fetched %d active entries from playlist %s", len(entries), url)
    return entries


def fetch_video_metadata(
    video_id: str, cookies_browser: Optional[str] = "firefox"
) -> dict[str, Any]:
    """Fetch full single-video JSON metadata via yt-dlp without downloading audio."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        *_ytdlp_cmd(),
        "--dump-json",
        "--skip-download",
        "--no-playlist",
        *_cookie_args(cookies_browser),
        url,
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        err = result.stderr.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"Failed to fetch metadata for '{video_id}': {err}")

    info = json.loads(result.stdout)
    return _normalize_yt_info(info, video_id)


def _normalize_yt_info(info: dict[str, Any], video_id: str) -> dict[str, Any]:
    artist = info.get("artist") or info.get("creator")
    if isinstance(artist, list):
        artist = ", ".join(str(a) for a in artist if a)
    return {
        "id": info.get("id") or video_id,
        "title": info.get("title") or "",
        "track": info.get("track"),
        "artist": artist,
        "album": info.get("album"),
        "genres": normalize_genres(info.get("genres") or info.get("genre")),
        "release_year": _parse_release_year(info),
        "duration": info.get("duration"),
        "thumbnail": _pick_thumbnail(info),
        "uploader": info.get("uploader") or info.get("channel"),
    }


def download_audio(
    video_id: str,
    staging_dir: Path,
    cookies_browser: Optional[str] = "firefox",
) -> tuple[Path, dict[str, Any]]:
    """Download a YouTube video as MP3 into *staging_dir* and return (mp3_path, metadata)."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(staging_dir / "%(id)s.%(ext)s")
    url = f"https://www.youtube.com/watch?v={video_id}"

    cmd = [
        *_ytdlp_cmd(),
        "--output", output_template,
        "--extract-audio",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "--no-playlist",
        "--write-info-json",
        "--sleep-requests", "1",
        "--sleep-interval", "2",
        *_cookie_args(cookies_browser),
        url,
    ]
    logger.debug("Downloading audio for %s", video_id)
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        cleanup_staging_artifacts(staging_dir, video_id)
        err = result.stderr.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"yt-dlp failed for '{video_id}': {err}")

    mp3_path = staging_dir / f"{video_id}.mp3"
    if not mp3_path.exists():
        cleanup_staging_artifacts(staging_dir, video_id)
        raise FileNotFoundError(f"Expected MP3 not found after download: {mp3_path}")

    info_path = staging_dir / f"{video_id}.info.json"
    meta: dict[str, Any] = {"id": video_id, "title": ""}
    if info_path.exists():
        try:
            raw_info = json.loads(info_path.read_text(encoding="utf-8"))
            meta = _normalize_yt_info(raw_info, video_id)
        except Exception as exc:
            logger.warning("Could not parse info.json for %s: %s", video_id, exc)
        finally:
            info_path.unlink(missing_ok=True)

    return mp3_path, meta


def cleanup_staging_artifacts(staging_dir: Path, video_id: str) -> None:
    """Remove any leftover partial/info files for *video_id* from *staging_dir*."""
    if not staging_dir.exists():
        return
    for p in staging_dir.glob(f"{video_id}.*"):
        try:
            p.unlink()
        except OSError:
            pass
