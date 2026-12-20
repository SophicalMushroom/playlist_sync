"""Filename sanitization and ID3 title/artist string cleaning."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# Keywords that indicate a meaningfully distinct audio version (must be preserved in ID3 title)
VERSION_QUALIFIERS = (
    "remix",
    "extended mix",
    "extended",
    "radio edit",
    "club mix",
    "original mix",
    "vip",
    "dub",
    "live",
    "acoustic",
    "cover",
    "mashup",
    "instrumental",
    "karaoke",
    "slowed",
    "reverb",
    "sped up",
    "nightcore",
    "gamerip",
    "unreleased",
    "remaster",
    "remastered",
    "demo",
    "acoustic version",
    "piano version",
    "orchestral",
)

# Noise terms inside brackets/parens that do NOT mark a distinct musical version
_NOISE_PATTERNS = (
    r"official\s+music\s+video",
    r"official\s+lyric\s+video",
    r"official\s+video",
    r"official\s+audio",
    r"official\s+visualizer",
    r"official\s+hd\s+video",
    r"official\s+mv",
    r"music\s+video",
    r"lyric\s+video",
    r"lyrics\s+video",
    r"with\s+lyrics",
    r"eng\.?\s*subbed\s*lyrics",
    r"full\s+song(?:\s*official\s*lyrics)?",
    r"official\s*lyrics",
    r"lyrics?",
    r"visualizer",
    r"audio",
    r"hd",
    r"hq",
    r"4k",
    r"1080p",
    r"720p",
    r"explicit",
    r"clean",
    r"ncs\s+release",
    r"monstercat\s+release",
    r"monstercat\s+lyric\s+video",
    r"armada\s+music",
    r"copyright\s+free\s+music",
)

_BRACKET_RE = re.compile(r"(\([^)]*\)|\[[^\]]*\])")
_NOISE_INNER_RE = re.compile(
    r"^(?:" + "|".join(_NOISE_PATTERNS) + r")(?:\s*[-|/,]?\s*(?:" + "|".join(_NOISE_PATTERNS) + r"))*$",
    re.IGNORECASE,
)
_TRAILING_NOISE_RE = re.compile(
    r"\s+(?:official\s+(?:music\s+)?video|official\s+audio|official\s+lyric\s+video|lyric\s+video|official\s+visualizer)\s*$",
    re.IGNORECASE,
)
_FEAT_PAREN_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+([^\)\]]+)[\)\]]",
    re.IGNORECASE,
)
_FEAT_INLINE_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring)\s+(.+)$",
    re.IGNORECASE,
)
_LEGACY_PREFIX_RE = re.compile(r"^\d+ - (.+)$")
_VERSION_QUAL_RE = re.compile(
    r"\b(" + "|".join(re.escape(q) for q in VERSION_QUALIFIERS) + r")\b",
    re.IGNORECASE,
)
_SPLIT_ARTIST_SEP_RE = re.compile(r"\s[-–—]\s")


@dataclass
class ParsedMetadata:
    title: str
    artists: list[str] = field(default_factory=list)
    version_qualifiers: list[str] = field(default_factory=list)
    artist_inferred: bool = False


def sanitize_filename(text: str) -> str:
    """Sanitize a string for use as a cross-platform MP3 filename stem.

    Preserves the original song/video title as closely as possible, removing
    only non-ASCII / control characters and filesystem-illegal characters.
    """
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    return text or "untitled"


def sanitize_metadata_text(text: str) -> str:
    """Remove only problematic control characters and normalize whitespace.

    Use this for metadata returned by enrichment sources (MusicBrainz, AcoustID,
    Gemini) so canonical titles and artist strings are not altered or stripped.
    """
    if not text:
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def strip_legacy_prefix(stem: str) -> str:
    """Remove a legacy numeric prefix such as '00042 - Song' -> 'Song'."""
    match = _LEGACY_PREFIX_RE.match(stem)
    return match.group(1) if match else stem


def unique_filename(
    library_path: Path,
    stem: str,
    youtube_id: Optional[str] = None,
    taken_lower: Optional[set[str]] = None,
) -> str:
    """Return a collision-free '<stem>.mp3' relative filename inside library_path."""
    taken = set(taken_lower or set())
    if library_path.exists():
        for entry in library_path.iterdir():
            if entry.is_file():
                taken.add(entry.name.lower())

    clean_stem = sanitize_filename(stem)
    candidate = f"{clean_stem}.mp3"
    if candidate.lower() not in taken:
        return candidate

    if youtube_id:
        yt_candidate = f"{clean_stem} [{youtube_id}].mp3"
        if yt_candidate.lower() not in taken:
            return yt_candidate

    counter = 2
    while True:
        numbered = f"{clean_stem} ({counter}).mp3"
        if numbered.lower() not in taken:
            return numbered
        counter += 1


def normalize_for_matching(text: str) -> str:
    """Lowercase alphanumeric-only normalization for fuzzy comparison."""
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", text.lower())


def extract_version_qualifiers(text: str) -> list[str]:
    """Return canonical lowercase version keywords found in *text*."""
    found: list[str] = []
    for match in _VERSION_QUAL_RE.finditer(text.lower()):
        q = match.group(1)
        if q == "remastered":
            q = "remaster"
        if q not in found:
            found.append(q)
    return found


def has_version_mismatch(title_a: str, title_b: str) -> bool:
    """Return True if one track has a major variant tag (remix/live/cover/etc.) lacking in the other."""
    major_tags = {
        "remix", "live", "cover", "mashup", "acoustic", "instrumental",
        "karaoke", "slowed", "sped up", "nightcore", "gamerip", "unreleased",
    }
    quals_a = {q for q in extract_version_qualifiers(title_a) if q in major_tags}
    quals_b = {q for q in extract_version_qualifiers(title_b) if q in major_tags}
    return quals_a != quals_b


def _split_guest_names(raw: str) -> list[str]:
    """Split a featuring clause like 'Selena Gomez & Marshmello' into artist names."""
    parts = re.split(r"\s*(?:,|&|\band\b)\s*", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def extract_featured_artists(text: str) -> tuple[str, list[str]]:
    """Extract featured artists from parenthetical or inline 'feat./ft.' phrases."""
    guests: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        guests.extend(_split_guest_names(match.group(1)))
        return ""

    cleaned = _FEAT_PAREN_RE.sub(_collect, text)
    # Only strip inline feat./ft. from the end of a segment (after stripping trailing noise)
    cleaned = _FEAT_INLINE_RE.sub(_collect, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned, guests


def strip_video_noise(text: str) -> str:
    """Remove video-upload boilerplate from a title while keeping version qualifiers."""
    def _filter_bracket(match: re.Match[str]) -> str:
        token = match.group(0)
        inner = token[1:-1].strip()
        if _VERSION_QUAL_RE.search(inner):
            return token
        if _NOISE_INNER_RE.match(inner):
            return ""
        return token

    out = _BRACKET_RE.sub(_filter_bracket, text)
    out = _TRAILING_NOISE_RE.sub("", out)
    out = re.sub(r"\s+", " ", out).strip(" -")
    return out


def _dedupe_artists(artists: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in artists:
        for part in re.split(r"\s*(?:,|;)\s*", raw.strip()):
            cleaned = re.sub(r"\s+", " ", part).strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                result.append(cleaned)
    return result


def format_artist_tag(artists: list[str]) -> str:
    """Format an artist list cleanly for ID3 TPE1 and SQLite storage."""
    return ", ".join(_dedupe_artists(artists))


def normalize_genres(genres: Any) -> list[str]:
    """Return trimmed, unique genre names while preserving their original order."""
    if genres is None:
        return []
    values = [genres] if isinstance(genres, str) else genres
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        for item in value.split(","):
            cleaned = item.strip()
            key = cleaned.casefold()
            if cleaned and key not in seen:
                seen.add(key)
                result.append(cleaned)
    return result


def _strip_leading_artist(title: str, artists: list[str]) -> str:
    """Remove redundant '<Artist> - ' prefix from *title* if it matches known artist(s)."""
    match = _SPLIT_ARTIST_SEP_RE.search(title)
    if not match:
        return title
    prefix = title[: match.start()].strip()
    rest = title[match.end() :].strip()
    if not rest:
        return title
    prefix_norm = normalize_for_matching(prefix)
    for artist in artists:
        artist_norm = normalize_for_matching(artist)
        if artist_norm and (
            prefix_norm == artist_norm
            or artist_norm in prefix_norm
            or prefix_norm in artist_norm
        ):
            return rest
    return title


def clean_artist_and_title(
    raw_title: str, known_artist: Optional[str] = None
) -> ParsedMetadata:
    """Parse and clean title & artist(s) for ID3 metadata (never for filenames).

    - Strips video boilerplate ('Official Video', 'Lyrics', '[HD]', etc.)
    - Preserves version qualifiers ('Remix', 'Live', 'Cover', 'Mashup', etc.)
    - Extracts featured artists into the returned artists list
    - Removes redundant leading '<Artist> - ' from the title when artist is known
    """
    title_work = strip_video_noise(raw_title)
    artists: list[str] = []
    artist_inferred = False

    if known_artist and known_artist.strip():
        ka_clean, ka_guests = extract_featured_artists(known_artist.strip())
        artists.extend([ka_clean] + ka_guests)
        title_work = _strip_leading_artist(title_work, artists)
        title_work, title_guests = extract_featured_artists(title_work)
        artists.extend(title_guests)
        title_work = strip_video_noise(title_work)
    else:
        sep = _SPLIT_ARTIST_SEP_RE.search(title_work)
        if sep:
            left = title_work[: sep.start()].strip()
            right = title_work[sep.end() :].strip()
            if left and right:
                left_clean, left_guests = extract_featured_artists(left)
                right_clean, right_guests = extract_featured_artists(right)
                artists.extend([left_clean] + left_guests + right_guests)
                title_work = strip_video_noise(right_clean)
                artist_inferred = True
        if not artist_inferred:
            title_work, title_guests = extract_featured_artists(title_work)
            artists.extend(title_guests)
            title_work = strip_video_noise(title_work)

    deduped = _dedupe_artists(artists)
    qualifiers = extract_version_qualifiers(title_work)
    final_title = re.sub(r"\s+", " ", title_work).strip() or raw_title.strip()
    return ParsedMetadata(
        title=final_title,
        artists=deduped,
        version_qualifiers=qualifiers,
        artist_inferred=artist_inferred,
    )


def alternate_interpretation(
    raw_title: str, known_artist: Optional[str] = None
) -> Optional[ParsedMetadata]:
    """Return the swapped 'Title - Artist' reading when a separator makes the order ambiguous.

    Only applicable when no artist is already known from source metadata (otherwise
    clean_artist_and_title's split is not a guess). Returns None when there is no
    ambiguous separator to swap.
    """
    if known_artist and known_artist.strip():
        return None

    title_work = strip_video_noise(raw_title)
    sep = _SPLIT_ARTIST_SEP_RE.search(title_work)
    if not sep:
        return None
    left = title_work[: sep.start()].strip()
    right = title_work[sep.end() :].strip()
    if not left or not right:
        return None

    # Swap the halves: treat the right side as the artist instead of the left.
    right_clean, right_guests = extract_featured_artists(right)
    left_clean, left_guests = extract_featured_artists(left)
    swapped_title = strip_video_noise(left_clean)
    swapped_artists = _dedupe_artists([right_clean] + right_guests + left_guests)
    if not swapped_title:
        return None

    return ParsedMetadata(
        title=swapped_title,
        artists=swapped_artists,
        version_qualifiers=extract_version_qualifiers(swapped_title),
        artist_inferred=True,
    )
