"""Tiered metadata enrichment pipeline: YouTube/ID3/filename -> Clean -> AcoustID+MB -> MB Search -> Gemini -> ID3."""

from __future__ import annotations

import difflib
import logging
import shutil
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from playlist_sync.cleaning import (
    ParsedMetadata,
    alternate_interpretation,
    clean_artist_and_title,
    format_artist_tag,
    has_version_mismatch,
    normalize_genres,
    normalize_for_matching,
    sanitize_metadata_text,
    strip_legacy_prefix,
)
from playlist_sync.db import DEFAULT_MUSICBRAINZ_ATTEMPTS, LibraryDB
from playlist_sync.gemini import (
    DEFAULT_CHUNK_SIZE as DEFAULT_GEMINI_CHUNK_SIZE,
    DEFAULT_GEMINI_MODEL,
    GeminiError,
    GeminiMatchResult,
    GeminiTrackInput,
    query_gemini_batch,
    resolve_batches,
)
from playlist_sync.tagging import crop_thumbnail_square, read_mp3_info, write_mp3_tags
from playlist_sync.youtube import fetch_video_metadata

logger = logging.getLogger("playlist_sync.enrich")

MB_USER_AGENT = "PlaylistSync/0.2.0 (https://github.com/SophicalMushroom/playlist_sync)"
MB_BASE_URL = "https://musicbrainz.org/ws/2"
CAA_BASE_URL = "https://coverartarchive.org"


class RateLimiter:
    """Simple monotonic rate limiter (MusicBrainz asks for <= 1 req/sec)."""

    def __init__(self, min_interval: float = 1.10) -> None:
        self.min_interval = min_interval
        self._last_call = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call = time.monotonic()


_mb_limiter = RateLimiter(1.1)
_acoustid_limiter = RateLimiter(0.4)

MB_CIRCUIT_BREAKER_THRESHOLD = 3
ACOUSTID_CIRCUIT_BREAKER_THRESHOLD = 3
GEMINI_CIRCUIT_BREAKER_THRESHOLD = 1

DEFAULT_DURATION_TOLERANCE_SEC = 60.0
# Score lost when the duration gap reaches the tolerance; scales linearly from 0
DURATION_PENALTY_MAX = 0.25


class AcoustIDSetupError(RuntimeError):
    """Raised when acoustid_api_key is configured but fpcalc or pyacoustid is unavailable."""


def validate_acoustid_setup(api_key: str) -> None:
    """Validate AcoustID prerequisites when an API key is configured.

    No-op when *api_key* is empty. Raises AcoustIDSetupError with install instructions
    if ``fpcalc`` is missing from PATH or ``pyacoustid`` is not installed.
    """
    if not (api_key or "").strip():
        return
    missing: list[str] = []
    if not shutil.which("fpcalc"):
        missing.append("Chromaprint ('fpcalc' on PATH)")
    try:
        import acoustid  # noqa: F401  # type: ignore[import-not-found]
    except ImportError:
        missing.append("pyacoustid (install with 'uv sync --extra fingerprint')")
    if missing:
        raise AcoustIDSetupError(
            "AcoustID API key is configured, but required dependency is missing: "
            + " and ".join(missing)
            + ". Install the missing dependency, or clear 'acoustid_api_key' / run with --offline."
        )


@dataclass
class _CircuitBreaker:
    """Tracks consecutive transient provider failures within a single enrichment run."""

    name: str
    threshold: int
    consecutive_failures: int = 0
    last_error: Optional[str] = None
    _forced_open: bool = False

    @property
    def is_open(self) -> bool:
        return self._forced_open or (
            self.threshold > 0 and self.consecutive_failures >= self.threshold
        )

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.last_error = None
        self._forced_open = False

    def record_failure(self, error: str) -> bool:
        """Record a failure and return True if this call just tripped the breaker."""
        was_open = self.is_open
        self.consecutive_failures += 1
        self.last_error = error
        return not was_open and self.is_open

    def trip(self, error: str) -> None:
        self.last_error = error
        self._forced_open = True


def score_candidate(
    query_title: str,
    query_artists: list[str],
    query_duration: Optional[float],
    cand_title: str,
    cand_artist: str,
    cand_duration: Optional[float],
    *,
    duration_tolerance: float = DEFAULT_DURATION_TOLERANCE_SEC,
) -> tuple[float, dict[str, Any]]:
    """Compute a 0.0-1.0 confidence score and breakdown for a candidate match."""
    q_title_norm = normalize_for_matching(query_title)
    c_title_norm = normalize_for_matching(cand_title)
    if not q_title_norm or not c_title_norm:
        return 0.0, {"reason": "empty_title"}

    # Duration gap lowers the score proportionally; only gaps beyond the tolerance are vetoed
    dur_score = 0.5
    dur_diff: Optional[float] = None
    duration_penalty = 0.0
    if query_duration is not None and cand_duration is not None:
        dur_diff = abs(query_duration - cand_duration)
        if dur_diff > duration_tolerance:
            return 0.0, {"reason": "duration_veto", "duration_diff": round(dur_diff, 2)}
        gap_ratio = dur_diff / max(duration_tolerance, 1.0)
        dur_score = 1.0 - gap_ratio
        duration_penalty = DURATION_PENALTY_MAX * gap_ratio

    title_sim = difflib.SequenceMatcher(None, q_title_norm, c_title_norm).ratio()

    if query_artists:
        q_artist_norm = normalize_for_matching(" ".join(query_artists))
        c_artist_norm = normalize_for_matching(cand_artist)
        artist_sim = difflib.SequenceMatcher(None, q_artist_norm, c_artist_norm).ratio()
        # Allow primary artist containment when guest features differ slightly
        primary_norm = normalize_for_matching(query_artists[0])
        if primary_norm and primary_norm in c_artist_norm:
            artist_sim = max(artist_sim, 0.90)
        base_score = 0.55 * title_sim + 0.35 * artist_sim + 0.10 * dur_score
    else:
        artist_sim = None
        # Without an artist query, keep max auto-confidence slightly cautious unless duration matches
        base_score = 0.80 * title_sim + 0.20 * dur_score
        if query_duration is None:
            base_score = min(base_score, 0.82)

    base_score -= duration_penalty

    version_penalty = 0.0
    if has_version_mismatch(query_title, cand_title):
        version_penalty = 0.20
        base_score = min(max(0.0, base_score - version_penalty), 0.78)

    final_score = round(max(0.0, min(1.0, base_score)), 4)
    breakdown = {
        "title_sim": round(title_sim, 3),
        "artist_sim": round(artist_sim, 3) if artist_sim is not None else None,
        "duration_diff": round(dur_diff, 2) if dur_diff is not None else None,
        "version_penalty": version_penalty,
    }
    return final_score, breakdown


def _format_mb_artist_credit(credits: list[Any]) -> list[str]:
    names: list[str] = []
    for credit in credits or []:
        if isinstance(credit, dict):
            name = (credit.get("artist") or {}).get("name") or credit.get("name")
            if name:
                names.append(str(name))
    return names


def _pick_mb_release(releases: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not releases:
        return None
    # Prefer official Album/Single releases with dates over bootlegs/compilations
    def _rank(rel: dict[str, Any]) -> tuple[int, int, str]:
        status = (rel.get("status") or "").lower()
        rg = rel.get("release-group") or {}
        primary = (rg.get("primary-type") or "").lower()
        status_rank = 0 if status == "official" else 1
        type_rank = 0 if primary == "album" else (1 if primary == "single" else 2)
        date_str = str(rel.get("date") or "9999")
        return (status_rank, type_rank, date_str)

    return sorted(releases, key=_rank)[0]


def _mb_get_json(
    url: str,
    *,
    label: str,
    max_attempts: int,
    session: requests.Session,
) -> Optional[dict[str, Any]]:
    """Perform a rate-limited MusicBrainz GET with HTTP 503 retry logic.

    Returns parsed JSON on HTTP 200, or ``None`` on clean misses (404 / other non-200).
    Raises on exhausted 503, 429, 5xx, network errors, or invalid JSON.
    """
    if max_attempts < 1:
        raise ValueError("MusicBrainz attempts must be at least 1")

    for attempt in range(max_attempts):
        _mb_limiter.wait()
        try:
            resp = session.get(
                url,
                headers={"User-Agent": MB_USER_AGENT, "Accept": "application/json"},
                timeout=12,
            )
        except requests.RequestException as exc:
            logger.warning("MusicBrainz request error for '%s': %s", label, exc)
            raise

        if resp.status_code != 503:
            break
        if attempt == max_attempts - 1:
            raise requests.HTTPError(
                f"MusicBrainz returned HTTP 503 after {max_attempts} attempt(s) for '{label}'; try again later",
                response=resp,
            )
        delay = 2 ** (attempt + 1)
        logger.warning("MusicBrainz returned HTTP 503 for '%s'; retrying in %s seconds", label, delay)
        time.sleep(delay)

    if resp.status_code == 429 or resp.status_code >= 500:
        raise requests.HTTPError(
            f"MusicBrainz returned HTTP {resp.status_code} for '{label}'; try again later",
            response=resp,
        )
    if resp.status_code != 200:
        logger.warning("MusicBrainz returned HTTP %s for '%s'", resp.status_code, label)
        return None
    try:
        return resp.json()
    except ValueError as exc:
        logger.warning("MusicBrainz JSON error for '%s': %s", label, exc)
        raise


def _extract_mb_release_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical release, year, genres, duration, and CAA URLs from an MB recording."""
    rel = _pick_mb_release(rec.get("releases") or [])
    rel_id = rel.get("id") if rel else None
    rel_title = rel.get("title") if rel else None
    rg = (rel or {}).get("release-group") or {}
    rg_id = rg.get("id")
    rel_date = str((rel or {}).get("date") or rg.get("first-release-date") or "")
    rel_year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
    raw_genres = rec.get("genres") or rec.get("tags") or []
    if isinstance(raw_genres, str):
        raw_genres = [raw_genres]
    mb_genres = normalize_genres(
        [
            value if isinstance(value, str) else value.get("name")
            for value in raw_genres
            if isinstance(value, (str, dict))
        ]
    )
    rec_dur = (rec["length"] / 1000.0) if rec.get("length") else None
    return {
        "mb_release_id": rel_id,
        "candidate_album": rel_title,
        "candidate_genres": mb_genres,
        "candidate_year": rel_year,
        "candidate_duration_sec": rec_dur,
        "cover_art_url": f"{CAA_BASE_URL}/release/{rel_id}/front-500" if rel_id else None,
        "fallback_cover_art_url": (
            f"{CAA_BASE_URL}/release-group/{rg_id}/front-500" if rg_id else None
        ),
    }


def lookup_musicbrainz_recording(
    recording_id: str,
    *,
    max_attempts: int = DEFAULT_MUSICBRAINZ_ATTEMPTS,
    session: Optional[requests.Session] = None,
) -> Optional[dict[str, Any]]:
    """Fetch canonical recording metadata (artists, releases, release-groups, genres, tags) by MBID."""
    if max_attempts < 1:
        raise ValueError("MusicBrainz attempts must be at least 1")
    mbid = (recording_id or "").strip()
    if not mbid:
        return None
    encoded_id = urllib.parse.quote(mbid, safe="")
    url = (
        f"{MB_BASE_URL}/recording/{encoded_id}"
        "?inc=artists+releases+release-groups+genres+tags&fmt=json"
    )
    sess = session or requests.Session()
    return _mb_get_json(url, label=f"recording {mbid}", max_attempts=max_attempts, session=sess)


def search_musicbrainz(
    title: str,
    artists: list[str],
    duration_sec: Optional[float],
    *,
    duration_tolerance: float = DEFAULT_DURATION_TOLERANCE_SEC,
    max_attempts: int = DEFAULT_MUSICBRAINZ_ATTEMPTS,
    session: Optional[requests.Session] = None,
) -> list[dict[str, Any]]:
    """Query MusicBrainz recording search and return scored candidates sorted descending."""
    if max_attempts < 1:
        raise ValueError("MusicBrainz attempts must be at least 1")
    if not title.strip():
        return []

    escaped_title = title.replace('"', '\\"')
    query_parts = [f'recording:"{escaped_title}"']
    if artists:
        escaped_artist = artists[0].replace('"', '\\"')
        query_parts.append(f'artist:"{escaped_artist}"')
    lucene_query = " AND ".join(query_parts)

    url = f"{MB_BASE_URL}/recording/?query={urllib.parse.quote(lucene_query)}&fmt=json&limit=8"
    sess = session or requests.Session()
    payload = _mb_get_json(url, label=title, max_attempts=max_attempts, session=sess)
    if not payload:
        return []

    candidates: list[dict[str, Any]] = []
    for rec in payload.get("recordings") or []:
        rec_title = rec.get("title") or ""
        rec_artists = _format_mb_artist_credit(rec.get("artist-credit") or [])
        rec_artist_str = format_artist_tag(rec_artists)
        rec_dur = (rec["length"] / 1000.0) if rec.get("length") else None

        score, breakdown = score_candidate(
            title,
            artists,
            duration_sec,
            rec_title,
            rec_artist_str,
            rec_dur,
            duration_tolerance=duration_tolerance,
        )
        if score <= 0.0:
            continue

        rel_fields = _extract_mb_release_fields(rec)
        if rel_fields["fallback_cover_art_url"]:
            breakdown["fallback_cover_art_url"] = rel_fields["fallback_cover_art_url"]

        candidates.append(
            {
                "provider": "musicbrainz",
                "mb_recording_id": rec.get("id"),
                "mb_release_id": rel_fields["mb_release_id"],
                "candidate_title": rec_title,
                "candidate_artist": rec_artist_str,
                "candidate_album": rel_fields["candidate_album"],
                "candidate_genres": rel_fields["candidate_genres"],
                "candidate_year": rel_fields["candidate_year"],
                "candidate_duration_sec": rec_dur,
                "cover_art_url": rel_fields["cover_art_url"],
                "score": score,
                "score_breakdown": breakdown,
            }
        )

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates


def lookup_acoustid(
    filepath: Path,
    api_key: str,
    duration_sec: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Chromaprint/AcoustID audio fingerprint lookup.

    Raises AcoustIDSetupError if *api_key* is set but ``fpcalc`` or ``pyacoustid`` is missing.
    Returns ``[]`` on corrupt/unreadable audio (FingerprintGenerationError) without raising.
    Propagates API/network errors so callers can record retryable failures and circuit-break.
    """
    if not (api_key or "").strip():
        return []
    validate_acoustid_setup(api_key)
    import acoustid  # type: ignore[import-not-found]

    _acoustid_limiter.wait()
    try:
        results = acoustid.match(api_key, str(filepath), meta="recordings")
    except acoustid.NoBackendError as exc:
        raise AcoustIDSetupError(
            "Chromaprint ('fpcalc') backend failed to run. Ensure fpcalc is installed and on PATH."
        ) from exc
    except acoustid.FingerprintGenerationError as exc:
        logger.warning("AcoustID could not fingerprint %s: %s", filepath.name, exc)
        return []

    by_mbid: dict[str, dict[str, Any]] = {}
    without_mbid: list[dict[str, Any]] = []
    for match_score, recording_id, rec_title, rec_artist in results:
        clean_title = sanitize_metadata_text(rec_title or "")
        clean_mbid = (recording_id or "").strip() or None
        # Keep title-less hits only when a recording MBID lets Tier 2 enrich them from MusicBrainz.
        if not clean_title and not clean_mbid:
            continue
        clean_artist = sanitize_metadata_text(rec_artist or "")
        score = round(float(match_score), 4)
        cand = {
            "provider": "acoustid",
            "mb_recording_id": clean_mbid,
            "mb_release_id": None,
            "candidate_title": clean_title,
            "candidate_artist": clean_artist,
            "candidate_album": None,
            "candidate_genres": [],
            "candidate_year": None,
            "candidate_duration_sec": duration_sec,
            "cover_art_url": None,
            "score": score,
            "score_breakdown": {"acoustid_score": score},
        }
        if clean_mbid:
            prev = by_mbid.get(clean_mbid)
            if prev is None or score > prev["score"]:
                by_mbid[clean_mbid] = cand
        else:
            without_mbid.append(cand)

    candidates = list(by_mbid.values()) + without_mbid
    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates


def _enrich_acoustid_candidates_with_mb(
    candidates: list[dict[str, Any]],
    *,
    auto_threshold: float,
    review_threshold: float,
    mb_attempts: int,
    session: Optional[requests.Session],
    mb_breaker: Optional[_CircuitBreaker],
    provider_errors: list[str],
    track_id: Any,
) -> list[dict[str, Any]]:
    """Enrich top eligible AcoustID hits via MusicBrainz recording lookup."""
    if not candidates:
        return []

    limit = 1 if candidates[0]["score"] >= auto_threshold else 3
    enriched_count = 0

    for cand in candidates:
        mbid = cand.get("mb_recording_id")
        if not mbid or cand["score"] < review_threshold or enriched_count >= limit:
            continue
        if mb_breaker is not None and mb_breaker.is_open:
            reason = mb_breaker.last_error or "circuit breaker open"
            provider_errors.append(f"MusicBrainz skipped (circuit breaker open: {reason})")
            cand["score_breakdown"]["mb_enriched"] = False
            break

        enriched_count += 1
        try:
            rec = lookup_musicbrainz_recording(
                mbid, max_attempts=mb_attempts, session=session
            )
            if mb_breaker is not None:
                mb_breaker.record_success()
        except Exception as exc:
            msg = str(exc)
            logger.warning(
                "MusicBrainz recording lookup failed for track #%s (mbid=%s): %s",
                track_id,
                mbid,
                msg,
            )
            provider_errors.append(f"MusicBrainz: {msg}")
            if mb_breaker is not None and mb_breaker.record_failure(msg):
                logger.warning(
                    "MusicBrainz circuit breaker opened after %d consecutive failures; "
                    "skipping MusicBrainz for remaining tracks in this run",
                    mb_breaker.threshold,
                )
            cand["score_breakdown"]["mb_enriched"] = False
            continue

        if not rec:
            cand["score_breakdown"]["mb_enriched"] = False
            continue

        rel_fields = _extract_mb_release_fields(rec)
        cand.update(
            {
                "mb_release_id": rel_fields["mb_release_id"],
                "candidate_album": rel_fields["candidate_album"],
                "candidate_genres": rel_fields["candidate_genres"],
                "candidate_year": rel_fields["candidate_year"],
                "candidate_duration_sec": rel_fields["candidate_duration_sec"]
                or cand.get("candidate_duration_sec"),
                "cover_art_url": rel_fields["cover_art_url"],
            }
        )
        if rel_fields["fallback_cover_art_url"]:
            cand["score_breakdown"]["fallback_cover_art_url"] = rel_fields[
                "fallback_cover_art_url"
            ]
        mb_title = sanitize_metadata_text(rec.get("title") or "")
        if mb_title:
            cand["candidate_title"] = mb_title
        mb_artists = _format_mb_artist_credit(rec.get("artist-credit") or [])
        if mb_artists:
            cand["candidate_artist"] = sanitize_metadata_text(format_artist_tag(mb_artists))
        cand["score_breakdown"]["mb_enriched"] = True

    return [c for c in candidates if c.get("candidate_title")]


def _merge_candidates(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge candidate lists, deduplicating by mb_recording_id while keeping best score & fields."""
    by_mbid: dict[str, dict[str, Any]] = {}
    without_mbid: list[dict[str, Any]] = []

    for cand in existing + incoming:
        mbid = (cand.get("mb_recording_id") or "").strip()
        if not mbid:
            without_mbid.append(cand)
            continue
        prev = by_mbid.get(mbid)
        if prev is None:
            by_mbid[mbid] = dict(cand)
            continue
        winner, loser = (cand, prev) if cand["score"] > prev["score"] else (prev, cand)
        merged = dict(winner)
        merged_breakdown = dict(loser.get("score_breakdown") or {})
        merged_breakdown.update(winner.get("score_breakdown") or {})
        merged["score_breakdown"] = merged_breakdown
        for key in (
            "mb_release_id",
            "candidate_album",
            "candidate_year",
            "candidate_duration_sec",
            "cover_art_url",
        ):
            if not merged.get(key) and loser.get(key):
                merged[key] = loser[key]
        if not merged.get("candidate_genres") and loser.get("candidate_genres"):
            merged["candidate_genres"] = loser["candidate_genres"]
        if not merged["score_breakdown"].get("fallback_cover_art_url") and (
            loser.get("score_breakdown") or {}
        ).get("fallback_cover_art_url"):
            merged["score_breakdown"]["fallback_cover_art_url"] = loser["score_breakdown"][
                "fallback_cover_art_url"
            ]
        by_mbid[mbid] = merged

    merged_list = list(by_mbid.values()) + without_mbid
    merged_list.sort(key=lambda c: c["score"], reverse=True)
    return merged_list


def _fallback_catalog_cover_url(cand: Optional[dict[str, Any]]) -> Optional[str]:
    if not cand:
        return None
    breakdown = cand.get("score_breakdown") or {}
    return breakdown.get("fallback_cover_art_url") or None


def download_cover_art(
    cover_art_url: Optional[str],
    fallback_thumb_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Optional[bytes]:
    """Fetch release cover art, then release-group cover art, else square-cropped YouTube thumb."""
    sess = session or requests.Session()
    headers = {"User-Agent": MB_USER_AGENT}

    for url in (cover_art_url, fallback_catalog_cover_url, fallback_thumb_url):
        if not url:
            continue
        try:
            resp = sess.get(url, headers=headers, timeout=12)
            if resp.status_code == 200 and resp.content:
                cropped = crop_thumbnail_square(resp.content)
                if cropped:
                    return cropped
        except Exception as exc:
            logger.debug("Cover art fetch failed for %s: %s", url, exc)
    return None


def resolve_cover_art(
    mp3_info: dict[str, Any],
    catalog_cover_url: Optional[str],
    yt_thumbnail_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Optional[bytes]:
    """Shared cover-art precedence rule, applied on every enrichment/review/fallback path.

    Priority: (1) existing embedded artwork is kept untouched; (2) otherwise the Cover Art
    Archive release cover; (3) otherwise the Cover Art Archive release-group cover;
    (4) otherwise the cropped square YouTube thumbnail. Returns None when nothing should
    be written (including when existing art should be left alone).
    """
    if mp3_info.get("has_art"):
        return None
    return download_cover_art(
        catalog_cover_url,
        yt_thumbnail_url,
        fallback_catalog_cover_url=fallback_catalog_cover_url,
        session=session,
    )


@dataclass
class _TrackContext:
    """Everything computed for one track after tiers 1-3, before Gemini/finalization."""

    track: dict[str, Any]
    mp3_path: Path
    mp3_info: dict[str, Any]
    duration_sec: Optional[float]
    parsed: ParsedMetadata
    fallback_title: str
    fallback_artist: str
    raw_album: Optional[str]
    raw_year: Optional[int]
    yt_genres: list[str]
    existing_genres: list[str]
    fallback_thumb: Optional[str]
    candidates: list[dict[str, Any]]
    best: Optional[dict[str, Any]]
    best_score: float
    auto_threshold: float
    review_threshold: float
    yt_title: Optional[str]
    yt_uploader: Optional[str]
    item_id: str
    alt_title: Optional[str] = None
    alt_artists: Optional[list[str]] = None
    provider_errors: list[str] = field(default_factory=list)


def prepare_enrichment_context(
    db: LibraryDB,
    track: dict[str, Any],
    *,
    yt_meta: Optional[dict[str, Any]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
    mb_breaker: Optional[_CircuitBreaker] = None,
    acoustid_breaker: Optional[_CircuitBreaker] = None,
    offline: bool = False,
) -> Optional[_TrackContext]:
    """Run tiers 1-3 (source extraction/cleaning, AcoustID+MB lookup, MB text search) for one track.

    Returns None for tag-locked tracks or tracks with a missing/absent file (nothing to do).
    Raises AcoustIDSetupError if ``acoustid_api_key`` is configured online without ``fpcalc``
    or ``pyacoustid``. Records transient provider errors in ``ctx.provider_errors`` so callers
    can still apply safe fallback tags immediately while marking the track ``fallback_retry``.
    """
    if track.get("tags_locked"):
        return None
    rel_path = track.get("file_path")
    if not rel_path:
        return None
    mp3_path = db.library_path / rel_path
    if not mp3_path.exists():
        return None

    mp3_info = read_mp3_info(mp3_path)
    duration_sec = track.get("duration_sec") or mp3_info.get("duration_sec")

    # Tier 1: Extract source metadata (YouTube JSON / DB / ID3 / filename) and clean strings
    if (
        yt_meta is None
        and fetch_yt_if_missing
        and not track.get("raw_yt_title")
        and track.get("youtube_id")
    ):
        cookies_browser = db.get_setting("cookies_browser", "firefox")
        try:
            yt_meta = fetch_video_metadata(track["youtube_id"], cookies_browser=cookies_browser)
        except Exception as exc:
            logger.warning("Could not fetch YouTube metadata for %s: %s", track["youtube_id"], exc)

    raw_title = (
        (yt_meta or {}).get("track")
        or (yt_meta or {}).get("title")
        or track.get("raw_yt_title")
        or mp3_info.get("title")
        or strip_legacy_prefix(mp3_path.stem)
    )
    raw_artist = (yt_meta or {}).get("artist") or mp3_info.get("artist")
    raw_album = (yt_meta or {}).get("album") or mp3_info.get("album")
    raw_year = (yt_meta or {}).get("release_year") or mp3_info.get("release_year")
    yt_genres = normalize_genres((yt_meta or {}).get("genres"))
    existing_genres = normalize_genres(track.get("genres") or mp3_info.get("genres"))
    fallback_thumb = (yt_meta or {}).get("thumbnail") or track.get("raw_yt_thumbnail")
    if duration_sec is None and yt_meta:
        duration_sec = yt_meta.get("duration")

    parsed = clean_artist_and_title(raw_title, known_artist=raw_artist)
    fallback_title = parsed.title
    fallback_artist = format_artist_tag(parsed.artists)
    alt = alternate_interpretation(raw_title, raw_artist)

    auto_threshold = db.get_float_setting("confidence_auto", 0.88)
    review_threshold = db.get_float_setting("confidence_review", 0.60)
    dur_tol = db.get_float_setting("duration_tolerance_sec", DEFAULT_DURATION_TOLERANCE_SEC)
    acoustid_key = (db.get_setting("acoustid_api_key", "") or "").strip()
    raw_mb_attempts = db.get_setting("musicbrainz_attempts")
    mb_attempts = int(raw_mb_attempts) if raw_mb_attempts is not None else DEFAULT_MUSICBRAINZ_ATTEMPTS

    candidates: list[dict[str, Any]] = []
    provider_errors: list[str] = []

    if offline:
        provider_errors.append("Offline mode: online lookups skipped")
    else:
        # Tier 2: AcoustID audio fingerprint lookup + MusicBrainz recording enrichment
        if acoustid_key:
            validate_acoustid_setup(acoustid_key)
            if acoustid_breaker is not None and acoustid_breaker.is_open:
                reason = acoustid_breaker.last_error or "circuit breaker open"
                provider_errors.append(f"AcoustID skipped (circuit breaker open: {reason})")
            else:
                fp_cands: list[dict[str, Any]] = []
                try:
                    fp_cands = lookup_acoustid(mp3_path, acoustid_key, duration_sec=duration_sec)
                    if acoustid_breaker is not None:
                        acoustid_breaker.record_success()
                except AcoustIDSetupError:
                    raise
                except Exception as exc:
                    msg = str(exc)
                    logger.warning(
                        "AcoustID lookup failed for track #%s ('%s'): %s; continuing to next tier",
                        track["id"],
                        parsed.title,
                        msg,
                    )
                    provider_errors.append(f"AcoustID: {msg}")
                    if acoustid_breaker is not None and acoustid_breaker.record_failure(msg):
                        logger.warning(
                            "AcoustID circuit breaker opened after %d consecutive failures; "
                            "skipping AcoustID for remaining tracks in this run",
                            acoustid_breaker.threshold,
                        )
                if fp_cands:
                    candidates = _enrich_acoustid_candidates_with_mb(
                        fp_cands,
                        auto_threshold=auto_threshold,
                        review_threshold=review_threshold,
                        mb_attempts=mb_attempts,
                        session=session,
                        mb_breaker=mb_breaker,
                        provider_errors=provider_errors,
                        track_id=track["id"],
                    )

        # Tier 3: MusicBrainz text search when Tier 2 did not reach auto_threshold
        if not candidates or candidates[0]["score"] < auto_threshold:
            if mb_breaker is not None and mb_breaker.is_open:
                reason = mb_breaker.last_error or "circuit breaker open"
                provider_errors.append(f"MusicBrainz skipped (circuit breaker open: {reason})")
            else:
                try:
                    mb_cands = search_musicbrainz(
                        parsed.title,
                        parsed.artists,
                        duration_sec,
                        duration_tolerance=dur_tol,
                        max_attempts=mb_attempts,
                        session=session,
                    )
                    if mb_breaker is not None:
                        mb_breaker.record_success()
                    if mb_cands:
                        candidates = _merge_candidates(candidates, mb_cands)
                except Exception as exc:
                    msg = str(exc)
                    logger.warning(
                        "MusicBrainz lookup failed for track #%s ('%s'): %s; continuing to next tier",
                        track["id"],
                        parsed.title,
                        msg,
                    )
                    provider_errors.append(f"MusicBrainz: {msg}")
                    if mb_breaker is not None and mb_breaker.record_failure(msg):
                        logger.warning(
                            "MusicBrainz circuit breaker opened after %d consecutive failures; "
                            "skipping MusicBrainz for remaining tracks in this run",
                            mb_breaker.threshold,
                        )

    best = candidates[0] if candidates else None
    best_score = best["score"] if best else 0.0

    return _TrackContext(
        track=track,
        mp3_path=mp3_path,
        mp3_info=mp3_info,
        duration_sec=duration_sec,
        parsed=parsed,
        fallback_title=fallback_title,
        fallback_artist=fallback_artist,
        raw_album=raw_album,
        raw_year=raw_year,
        yt_genres=yt_genres,
        existing_genres=existing_genres,
        fallback_thumb=fallback_thumb,
        candidates=candidates,
        best=best,
        best_score=best_score,
        auto_threshold=auto_threshold,
        review_threshold=review_threshold,
        yt_title=(yt_meta or {}).get("title") or track.get("raw_yt_title"),
        yt_uploader=(yt_meta or {}).get("uploader") or track.get("raw_yt_uploader"),
        item_id=str(track["id"]),
        alt_title=alt.title if alt else None,
        alt_artists=alt.artists if alt else None,
        provider_errors=provider_errors,
    )


def _finalize_auto(db: LibraryDB, ctx: _TrackContext, *, session: Optional[requests.Session] = None) -> str:
    """Tier 4: write a high-confidence MusicBrainz/AcoustID match directly to ID3 + SQLite."""
    best = ctx.best
    assert best is not None
    final_title = sanitize_metadata_text(best["candidate_title"] or ctx.fallback_title)
    final_artist = sanitize_metadata_text(best["candidate_artist"] or ctx.fallback_artist)
    final_album = sanitize_metadata_text(best.get("candidate_album") or ctx.raw_album or "")
    final_genres = normalize_genres(
        ctx.yt_genres + normalize_genres(best.get("candidate_genres")) + ctx.existing_genres
    )
    final_year = best.get("candidate_year") or ctx.raw_year
    cover_bytes = resolve_cover_art(
        ctx.mp3_info,
        best.get("cover_art_url"),
        ctx.fallback_thumb,
        fallback_catalog_cover_url=_fallback_catalog_cover_url(best),
        session=session,
    )

    write_mp3_tags(
        ctx.mp3_path,
        title=final_title,
        artist=final_artist,
        album=final_album,
        genres=final_genres,
        release_year=final_year,
        cover_bytes=cover_bytes,
        youtube_id=ctx.track.get("youtube_id"),
        source=ctx.track.get("source"),
        clear_blank_standard=True,
    )
    with db.transaction():
        db.replace_pending_candidates(ctx.track["id"], [])
        db.update_track(
            ctx.track["id"],
            title=final_title,
            artist=final_artist or None,
            album=final_album or None,
            genres=final_genres,
            release_year=final_year,
            duration_sec=ctx.duration_sec,
            raw_yt_title=ctx.yt_title,
            raw_yt_uploader=ctx.yt_uploader,
            raw_yt_thumbnail=ctx.fallback_thumb,
            enrichment_status="auto_tagged",
            enrichment_confidence=ctx.best_score,
            enrichment_error=None,
        )
    return "auto_tagged"


def _apply_fallback_tags(ctx: _TrackContext, *, session: Optional[requests.Session] = None) -> list[str]:
    """Write conservative safe-fallback ID3 tags without wiping existing populated fields."""
    cover_bytes = resolve_cover_art(ctx.mp3_info, None, ctx.fallback_thumb, session=session)
    fallback_genres = normalize_genres(ctx.yt_genres + ctx.existing_genres)
    write_mp3_tags(
        ctx.mp3_path,
        title=ctx.fallback_title,
        artist=ctx.fallback_artist,
        album=ctx.raw_album or "",
        genres=fallback_genres,
        release_year=ctx.raw_year,
        cover_bytes=cover_bytes,
        youtube_id=ctx.track.get("youtube_id"),
        source=ctx.track.get("source"),
        clear_blank_standard=False,
    )
    return fallback_genres


def _finalize_review(
    db: LibraryDB,
    ctx: _TrackContext,
    candidates_for_review: list[dict[str, Any]],
    *,
    confidence: Optional[float],
    session: Optional[requests.Session] = None,
) -> str:
    fallback_genres = _apply_fallback_tags(ctx, session=session)
    saved_artist = ctx.fallback_artist or ctx.mp3_info.get("artist") or ctx.track.get("artist") or None
    with db.transaction():
        db.replace_pending_candidates(ctx.track["id"], candidates_for_review)
        db.update_track(
            ctx.track["id"],
            title=ctx.fallback_title,
            artist=saved_artist,
            album=ctx.raw_album or None,
            genres=fallback_genres,
            release_year=ctx.raw_year,
            duration_sec=ctx.duration_sec,
            raw_yt_title=ctx.yt_title,
            raw_yt_uploader=ctx.yt_uploader,
            raw_yt_thumbnail=ctx.fallback_thumb,
            enrichment_status="pending_review",
            enrichment_confidence=confidence,
            enrichment_error=None,
        )
    return "pending_review"


def _finalize_fallback_only(
    db: LibraryDB,
    ctx: _TrackContext,
    *,
    retryable_error: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> str:
    fallback_genres = _apply_fallback_tags(ctx, session=session)
    saved_artist = ctx.fallback_artist or ctx.mp3_info.get("artist") or ctx.track.get("artist") or None
    status = "fallback_retry" if retryable_error else "fallback_only"
    with db.transaction():
        db.replace_pending_candidates(ctx.track["id"], [])
        db.update_track(
            ctx.track["id"],
            title=ctx.fallback_title,
            artist=saved_artist,
            album=ctx.raw_album or None,
            genres=fallback_genres,
            release_year=ctx.raw_year,
            duration_sec=ctx.duration_sec,
            raw_yt_title=ctx.yt_title,
            raw_yt_uploader=ctx.yt_uploader,
            raw_yt_thumbnail=ctx.fallback_thumb,
            enrichment_status=status,
            enrichment_confidence=ctx.best_score if ctx.best else None,
            enrichment_error=retryable_error,
        )
    return status


def _gemini_candidate_from_result(
    gem_result: GeminiMatchResult, model: str
) -> dict[str, Any]:
    return {
        "provider": "gemini",
        "mb_recording_id": None,
        "mb_release_id": None,
        "candidate_title": gem_result.title,
        "candidate_artist": format_artist_tag(gem_result.artists),
        "candidate_album": gem_result.album,
        "candidate_genres": normalize_genres(gem_result.genres),
        "candidate_year": None,
        "candidate_duration_sec": None,
        "cover_art_url": None,
        "score": gem_result.confidence if gem_result.confidence is not None else 0.0,
        "score_breakdown": {"model": model, "self_reported": True},
    }


def _finalize_resolution(
    db: LibraryDB,
    ctx: _TrackContext,
    gem_result: Optional[GeminiMatchResult],
    model: str,
    *,
    gemini_error: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> str:
    """Resolve tier 4 for a below-auto-threshold track once any Gemini result is known.

    Every valid Gemini match always goes to review (its score is self-reported/unverified
    and never compared with catalog scores). Gemini candidates are ordered first. When Gemini
    says not_found (or is disabled), fall back to any reviewable catalog candidate, else write
    safe fallback tags — marked ``fallback_retry`` if any enabled provider errored, or
    ``fallback_only`` if all enabled providers returned a clean miss.
    """
    if gem_result is not None and gem_result.match_status == "match":
        gemini_candidate = _gemini_candidate_from_result(gem_result, model)
        candidates_for_review = [gemini_candidate] + ctx.candidates[:3]
        return _finalize_review(
            db, ctx, candidates_for_review, confidence=gemini_candidate["score"], session=session
        )

    if ctx.best is not None and ctx.best_score >= ctx.review_threshold:
        return _finalize_review(
            db, ctx, ctx.candidates[:3], confidence=ctx.best_score, session=session
        )

    errors = list(ctx.provider_errors)
    if gemini_error:
        errors.append(gemini_error)
    retryable_error = "; ".join(errors)[:500] if errors else None
    return _finalize_fallback_only(
        db, ctx, retryable_error=retryable_error, session=session
    )


def _build_gemini_input(ctx: _TrackContext) -> GeminiTrackInput:
    return GeminiTrackInput(
        item_id=ctx.item_id,
        filename_basename=ctx.mp3_path.name,
        cleaned_title=ctx.fallback_title,
        artist_candidates=ctx.parsed.artists,
        existing_title=ctx.track.get("title"),
        existing_artist=ctx.track.get("artist"),
        existing_album=ctx.track.get("album"),
        existing_genres=ctx.existing_genres,
        alt_title=ctx.alt_title,
        alt_artists=ctx.alt_artists,
    )


def _gemini_settings(db: LibraryDB, use_gemini: bool) -> tuple[bool, str, str]:
    api_key = db.get_setting("gemini_api_key", "") or ""
    enabled = use_gemini and bool(api_key)
    model = db.get_setting("gemini_model", DEFAULT_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL
    return enabled, api_key, model


def enrich_track(
    db: LibraryDB,
    track: dict[str, Any],
    *,
    yt_meta: Optional[dict[str, Any]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
    use_gemini: bool = True,
    gemini_session: Optional[requests.Session] = None,
    offline: bool = False,
) -> str:
    """Run the tiered metadata enrichment pipeline for one track.

    Returns the resulting enrichment status:
      'skipped_locked', 'auto_tagged', 'pending_review', 'fallback_only', or 'fallback_retry'.

    Transient provider errors still apply conservative fallback tags immediately while
    marking the track ``fallback_retry`` so future ``enrich`` runs retry it automatically.
    """
    ctx = prepare_enrichment_context(
        db,
        track,
        yt_meta=yt_meta,
        fetch_yt_if_missing=fetch_yt_if_missing,
        session=session,
        offline=offline,
    )
    if ctx is None:
        return "skipped_locked"

    if ctx.best_score >= ctx.auto_threshold:
        return _finalize_auto(db, ctx, session=session)

    gemini_enabled, api_key, model = _gemini_settings(db, use_gemini and not offline)
    if not gemini_enabled:
        return _finalize_resolution(db, ctx, None, model, session=session)

    gemini_input = _build_gemini_input(ctx)
    gem_result: Optional[GeminiMatchResult] = None
    gem_error: Optional[str] = None
    try:
        gem_results = query_gemini_batch(
            [gemini_input], api_key=api_key, model=model, session=gemini_session
        )
        gem_result = gem_results.get(ctx.item_id)
        if gem_result is None:
            gem_error = "Gemini returned no usable result"
            logger.warning(
                "Gemini returned no usable result for track #%s; continuing to next tier",
                track["id"],
            )
    except Exception as exc:
        gem_error = f"Gemini: {exc}"
        logger.warning(
            "Gemini lookup failed for track #%s: %s; continuing to next tier",
            track["id"],
            exc,
        )
    return _finalize_resolution(
        db, ctx, gem_result, model, gemini_error=gem_error, session=session
    )


def finalize_enrichment_contexts(
    db: LibraryDB,
    contexts: list[_TrackContext],
    *,
    use_gemini: bool = True,
    gemini_session: Optional[requests.Session] = None,
    gemini_chunk_size: int = DEFAULT_GEMINI_CHUNK_SIZE,
    gemini_breaker: Optional[_CircuitBreaker] = None,
    session: Optional[requests.Session] = None,
    offline: bool = False,
    progress_cb: Optional[Callable[[_TrackContext, str], None]] = None,
) -> dict[int, str]:
    """Finalize already-prepared contexts, batching any Gemini calls for unresolved tracks.

    Contexts above the auto-confidence threshold are finalized immediately (no Gemini call
    needed). Remaining tracks are resolved together in Gemini request batches (respecting
    *gemini_breaker* when supplied). Tracks with no auto/review match still receive safe
    fallback tags immediately, marked ``fallback_retry`` if any enabled provider errored or
    ``fallback_only`` when all enabled providers returned a clean miss.
    """
    statuses: dict[int, str] = {}
    unresolved: list[_TrackContext] = []

    for ctx in contexts:
        if ctx.best_score >= ctx.auto_threshold:
            status = _finalize_auto(db, ctx, session=session)
            statuses[ctx.track["id"]] = status
            if progress_cb:
                progress_cb(ctx, status)
        else:
            unresolved.append(ctx)

    if not unresolved:
        return statuses

    gemini_enabled, api_key, model = _gemini_settings(db, use_gemini and not offline)
    gemini_results: dict[str, GeminiMatchResult] = {}
    failed_item_ids: set[str] = set()
    batch_error_summary: Optional[str] = None

    if gemini_enabled:
        if gemini_breaker is not None and gemini_breaker.is_open:
            reason = gemini_breaker.last_error or "circuit breaker open"
            batch_error_summary = f"Gemini skipped (circuit breaker open: {reason})"
            failed_item_ids.update(ctx.item_id for ctx in unresolved)
        else:
            max_consec = gemini_breaker.threshold if gemini_breaker is not None else None
            outcome = resolve_batches(
                [_build_gemini_input(ctx) for ctx in unresolved],
                api_key=api_key,
                model=model,
                chunk_size=gemini_chunk_size,
                session=gemini_session,
                max_consecutive_errors=max_consec,
            )
            gemini_results = outcome.results
            failed_item_ids = outcome.failed_item_ids
            for msg in outcome.errors:
                logger.error("Gemini batch enrichment error: %s", msg)
            if outcome.errors:
                batch_error_summary = f"Gemini: {outcome.errors[-1]}"
            if outcome.circuit_open and gemini_breaker is not None:
                gemini_breaker.trip(outcome.errors[-1] if outcome.errors else "Gemini batch failed")

    for ctx in unresolved:
        tid = ctx.track["id"]
        gem_result = gemini_results.get(ctx.item_id) if gemini_enabled else None
        gem_error: Optional[str] = None
        if gemini_enabled and gem_result is None:
            if ctx.item_id in failed_item_ids and batch_error_summary:
                gem_error = batch_error_summary
            else:
                gem_error = "Gemini returned no usable result"
            logger.warning(
                "Gemini returned no usable result for track #%s; continuing to next tier",
                tid,
            )
        status = _finalize_resolution(
            db, ctx, gem_result, model, gemini_error=gem_error, session=session
        )
        statuses[tid] = status
        if progress_cb:
            progress_cb(ctx, status)

    return statuses


def enrich_tracks_batch(
    db: LibraryDB,
    tracks: list[dict[str, Any]],
    *,
    yt_meta_map: Optional[dict[int, dict[str, Any]]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
    use_gemini: bool = True,
    gemini_session: Optional[requests.Session] = None,
    gemini_chunk_size: int = DEFAULT_GEMINI_CHUNK_SIZE,
    offline: bool = False,
    progress_cb: Optional[Callable[[dict[str, Any], str], None]] = None,
) -> dict[int, str]:
    """Run tiered enrichment in chunks, persisting each chunk immediately.

    Processes tracks in chunks of *gemini_chunk_size* so interrupting with Ctrl+C preserves
    all completed chunks. Maintains run-level circuit breakers for AcoustID, MusicBrainz, and
    Gemini so outages fail fast into safe ``fallback_retry`` tags instead of hammering failing
    APIs. Raises AcoustIDSetupError immediately if ``acoustid_api_key`` is configured online
    without ``fpcalc`` or ``pyacoustid``.
    Returns {track_id: status}, where status is one of 'skipped_locked', 'auto_tagged',
    'pending_review', 'fallback_only', 'fallback_retry', or 'error'.
    """
    yt_meta_map = yt_meta_map or {}
    statuses: dict[int, str] = {}
    track_by_id = {t["id"]: t for t in tracks}
    chunk_size = max(1, gemini_chunk_size)

    if not offline:
        validate_acoustid_setup(db.get_setting("acoustid_api_key", "") or "")

    mb_breaker = _CircuitBreaker("MusicBrainz", MB_CIRCUIT_BREAKER_THRESHOLD)
    acoustid_breaker = _CircuitBreaker("AcoustID", ACOUSTID_CIRCUIT_BREAKER_THRESHOLD)
    gemini_breaker = _CircuitBreaker("Gemini", GEMINI_CIRCUIT_BREAKER_THRESHOLD)

    def _cb(ctx: _TrackContext, status: str) -> None:
        if progress_cb:
            progress_cb(track_by_id[ctx.track["id"]], status)

    for start in range(0, len(tracks), chunk_size):
        chunk = tracks[start : start + chunk_size]
        contexts: list[_TrackContext] = []

        for track in chunk:
            tid = track["id"]
            try:
                ctx = prepare_enrichment_context(
                    db,
                    track,
                    yt_meta=yt_meta_map.get(tid),
                    fetch_yt_if_missing=fetch_yt_if_missing,
                    session=session,
                    mb_breaker=mb_breaker,
                    acoustid_breaker=acoustid_breaker,
                    offline=offline,
                )
            except AcoustIDSetupError:
                raise
            except Exception as exc:
                logger.warning("Enrichment preparation failed for track #%s: %s", tid, exc)
                statuses[tid] = "error"
                if progress_cb:
                    progress_cb(track, "error")
                continue

            if ctx is None:
                statuses[tid] = "skipped_locked"
                if progress_cb:
                    progress_cb(track, "skipped_locked")
                continue
            contexts.append(ctx)

        if contexts:
            statuses.update(
                finalize_enrichment_contexts(
                    db,
                    contexts,
                    use_gemini=use_gemini,
                    gemini_session=gemini_session,
                    gemini_chunk_size=gemini_chunk_size,
                    gemini_breaker=gemini_breaker,
                    session=session,
                    offline=offline,
                    progress_cb=_cb if progress_cb else None,
                )
            )

    return statuses
