"""Tests for filename preservation/sanitization and ID3 title/artist cleaning."""

from pathlib import Path

from playlist_sync.cleaning import (
    alternate_interpretation,
    clean_artist_and_title,
    format_artist_tag,
    has_version_mismatch,
    sanitize_filename,
    strip_legacy_prefix,
    unique_filename,
)


def test_sanitize_filename_preserves_video_tags_and_only_removes_illegal_chars() -> None:
    raw = 'Dua Lipa - Levitating (Official Music Video) / 4K: "HD"?'
    sanitized = sanitize_filename(raw)
    assert "(Official Music Video)" in sanitized
    assert sanitized == "Dua Lipa - Levitating (Official Music Video) 4K HD"


def test_strip_legacy_prefix() -> None:
    assert strip_legacy_prefix("00042 - Yanni - Aria") == "Yanni - Aria"
    assert strip_legacy_prefix("23-03 Fisher Price - Popcorn 2002") == "23-03 Fisher Price - Popcorn 2002"


def test_unique_filename_disambiguates_collisions(tmp_path: Path) -> None:
    (tmp_path / "Intro.mp3").write_bytes(b"a")
    assert unique_filename(tmp_path, "Intro", youtube_id="abc123") == "Intro [abc123].mp3"
    (tmp_path / "Intro [abc123].mp3").write_bytes(b"b")
    assert unique_filename(tmp_path, "Intro", youtube_id="abc123") == "Intro (2).mp3"


def test_clean_artist_and_title_strips_noise_and_moves_feat_to_artist() -> None:
    parsed = clean_artist_and_title(
        "Pitbull - Feel This Moment (Official Video) ft. Christina Aguilera"
    )
    assert parsed.title == "Feel This Moment"
    assert format_artist_tag(parsed.artists) == "Pitbull; Christina Aguilera"


def test_clean_artist_and_title_preserves_version_qualifiers() -> None:
    parsed = clean_artist_and_title(
        "Nadia Ali - Rapture (Avicii Remix) [Official Music Video]"
    )
    assert parsed.title == "Rapture (Avicii Remix)"
    assert format_artist_tag(parsed.artists) == "Nadia Ali"
    assert "remix" in parsed.version_qualifiers


def test_clean_artist_and_title_with_known_artist_strips_redundant_prefix() -> None:
    parsed = clean_artist_and_title(
        "The Chainsmokers - Roses (Official Audio) ft. ROZES",
        known_artist="The Chainsmokers",
    )
    assert parsed.title == "Roses"
    assert format_artist_tag(parsed.artists) == "The Chainsmokers; ROZES"


def test_has_version_mismatch_guards_remixes_and_live_tracks() -> None:
    assert has_version_mismatch("Rapture (Avicii Remix)", "Rapture") is True
    assert has_version_mismatch("Rapture (Avicii Remix)", "Rapture (Extended Remix)") is False
    assert has_version_mismatch("Aria (Live)", "Aria") is True


def test_alternate_interpretation_swaps_ambiguous_artist_title_order() -> None:
    alt = alternate_interpretation("Popcorn - Fisher Price")
    assert alt is not None
    assert alt.title == "Popcorn"
    assert alt.artists == ["Fisher Price"]


def test_alternate_interpretation_returns_none_when_artist_known() -> None:
    assert alternate_interpretation("Popcorn - Fisher Price", known_artist="Gershon Kingsley") is None


def test_alternate_interpretation_returns_none_without_a_separator() -> None:
    assert alternate_interpretation("Just A Title") is None
