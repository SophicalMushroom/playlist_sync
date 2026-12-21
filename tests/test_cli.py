"""End-to-end Typer CLI tests using CliRunner."""

from __future__ import annotations

from pathlib import Path
from typing import Callable
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from playlist_sync import __version__
from playlist_sync.cli import app
from playlist_sync.db import LibraryDB
from playlist_sync.tagging import read_mp3_info

runner = CliRunner()


def test_cli_version() -> None:
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0, res.output
    assert res.output.strip() == f"playlist-sync {__version__}"


def test_cli_config_musicbrainz_attempts_applies_to_enrichment(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    make_mp3(lib_dir / "Song.mp3")
    with db.transaction():
        db.conn.execute("DELETE FROM settings WHERE key = 'musicbrainz_attempts'")
        db.insert_track(
            youtube_id=None, file_path="Song.mp3", source="manual", status="active", position=1,
        )

    args = ["--library", str(lib_dir), "config"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "musicbrainz_attempts" in result.output

    result = runner.invoke(app, args + ["--musicbrainz-attempts", "3"])
    assert result.exit_code == 0, result.output
    with LibraryDB.open(lib_dir) as reopened:
        assert reopened.get_setting("musicbrainz_attempts") == "3"

    result = runner.invoke(app, args + ["--musicbrainz-attempts", "0"])
    assert result.exit_code != 0
    with LibraryDB.open(lib_dir) as reopened:
        assert reopened.get_setting("musicbrainz_attempts") == "3"

    unavailable = MagicMock(status_code=503)
    success = MagicMock(status_code=200)
    success.json.return_value = {"recordings": []}
    session = MagicMock()
    session.get.side_effect = [unavailable, unavailable, success]
    with patch("playlist_sync.enrich.requests.Session", return_value=session), patch(
        "playlist_sync.enrich._mb_limiter.wait"
    ), patch("playlist_sync.enrich.time.sleep"):
        result = runner.invoke(app, ["--library", str(lib_dir), "enrich", "--no-gemini"])

    assert result.exit_code == 0, result.output
    assert session.get.call_count == 3
    with LibraryDB.open(lib_dir) as reopened:
        assert reopened.list_tracks()[0]["enrichment_status"] == "fallback_only"


def test_cli_init_add_move_tag_list_remove_restore_doctor(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    ext_a = make_mp3(tmp_path / "Alpha Track.mp3")
    ext_b = make_mp3(tmp_path / "Beta Track.mp3")

    res = runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLCLI", "--library", str(lib), "--no-download"],
    )
    assert res.exit_code == 0, res.output

    # Add two MP3s without network enrichment
    res = runner.invoke(app, ["add", str(ext_a), str(ext_b), "--no-enrich"])
    assert res.exit_code == 0, res.output

    # List works from any cwd thanks to default pointer saved by init
    res = runner.invoke(app, ["list"])
    assert res.exit_code == 0
    assert "Alpha Track" in res.output
    assert "Beta Track" in res.output

    # Move Beta Track to position 1
    res = runner.invoke(app, ["move", "Beta", "--top"])
    assert res.exit_code == 0, res.output
    m3u = (lib / "MasterPlaylist.m3u8").read_text(encoding="utf-8")
    assert m3u.splitlines()[2] == "Beta Track.mp3"

    # Tag Alpha Track manually and verify it stays locked
    res = runner.invoke(
        app,
        [
            "tag",
            "Alpha",
            "--title",
            "Alpha",
            "--artist",
            "DJ Alpha",
            "--album",
            "Singles",
            "--genre",
            "Rock, Pop",
        ],
    )
    assert res.exit_code == 0, res.output

    with LibraryDB.open(lib) as db:
        alpha = db.find_tracks("Alpha")[0]
        assert alpha["artist"] == "DJ Alpha"
        assert alpha["genres"] == ["Rock", "Pop"]
        assert alpha["tags_locked"] == 1
    assert read_mp3_info(lib / "Alpha Track.mp3")["genres"] == ["Rock", "Pop"]

    res = runner.invoke(app, ["tag", "Alpha", "--genre", "Jazz"])
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        assert db.find_tracks("Alpha")[0]["genres"] == ["Jazz"]
    assert read_mp3_info(lib / "Alpha Track.mp3")["genres"] == ["Jazz"]

    # Remove Beta Track
    res = runner.invoke(app, ["remove", "Beta", "-y"])
    assert res.exit_code == 0, res.output
    assert not (lib / "Beta Track.mp3").exists()

    # Doctor passes cleanly
    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0, res.output
    assert "All checks passed" in res.output


def test_cli_review_accepts_candidate_and_notifies(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLREV", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Uncertain Song.mp3")

    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id="yt_rev",
                file_path="Uncertain Song.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Uncertain Song",
                genres=["Indie"],
                enrichment_status="pending_review",
                enrichment_confidence=0.75,
            )
            db.replace_pending_candidates(
                tid,
                [
                    {
                        "provider": "musicbrainz",
                        "mb_recording_id": "rec-99",
                        "mb_release_id": None,
                        "candidate_title": "Uncertain Song",
                        "candidate_artist": "True Artist",
                        "candidate_album": "True Album",
                        "candidate_genres": ["Pop"],
                        "candidate_year": 2020,
                        "candidate_duration_sec": 3.1,
                        "cover_art_url": None,
                        "score": 0.75,
                    }
                ],
            )

    res = runner.invoke(app, ["status"])
    assert "need metadata review" in res.output

    with patch("playlist_sync.cli.resolve_cover_art", return_value=None):
        res = runner.invoke(app, ["review"], input="1\n", env={"COLUMNS": "220"})
    assert res.exit_code == 0, res.output
    assert (
        "[1] Title: Uncertain Song | Artist: True Artist | Album: True Album | Genres: Pop "
        "| Year: 2020 | Provider: musicbrainz | Score: 0.75 | Dur: 0:03"
    ) in " ".join(res.output.split())

    with LibraryDB.open(lib) as db:
        t = db.get_by_youtube_id("yt_rev")
        assert t["artist"] == "True Artist"
        assert t["album"] == "True Album"
        assert t["genres"] == ["Indie", "Pop"]
        assert t["enrichment_status"] == "reviewed"
        assert t["enrichment_source"] == "musicbrainz"
        assert t["enrichment_provenance"] == {
            "match": "musicbrainz",
            "providers": ["musicbrainz", "youtube"],
            "fields": {
                "title": "musicbrainz",
                "artist": "musicbrainz",
                "album": "musicbrainz",
                "year": "musicbrainz",
                "genres": ["youtube", "musicbrainz"],
                "cover": None,
            },
        }
        assert t["tags_locked"] == 1
    assert read_mp3_info(lib / "Uncertain Song.mp3")["genres"] == ["Indie", "Pop"]


def test_cli_rejects_non_mp3_and_supports_restore_and_export(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLX", "--library", str(lib), "--no-download"],
    )
    bad_file = tmp_path / "track.m4a"
    bad_file.write_bytes(b"not-mp3")
    res = runner.invoke(app, ["add", str(bad_file)])
    assert res.exit_code != 0
    assert "Only .mp3 files are supported" in res.output

    make_mp3(lib / "Track.mp3")
    with LibraryDB.open(lib) as db:
        with db.transaction():
            db.insert_track(
                youtube_id="yt_del",
                file_path="Track.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Track",
            )

    res = runner.invoke(app, ["remove", "Track", "-y"])
    assert res.exit_code == 0, res.output
    res = runner.invoke(app, ["restore", "yt_del"])
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        assert db.get_by_youtube_id("yt_del") is None

    # Export dry-run on empty library works cleanly
    usb = tmp_path / "USB"
    res = runner.invoke(app, ["export", str(usb), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert not usb.exists()


def test_cli_config_masks_gemini_key_and_supports_clear(
    tmp_path: Path,
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLCFG", "--library", str(lib), "--no-download"],
    )

    res = runner.invoke(app, ["config", "--gemini-key", "SuperSecretKey123"])
    assert res.exit_code == 0, res.output
    assert "SuperSecretKey123" not in res.output
    assert "Su" in res.output and "23" in res.output  # masked but recognizable prefix/suffix
    with LibraryDB.open(lib) as db:
        assert db.get_setting("gemini_api_key") == "SuperSecretKey123"

    res = runner.invoke(app, ["config", "--gemini-key", "x", "--clear-gemini-key"])
    assert res.exit_code != 0

    res = runner.invoke(app, ["config", "--clear-gemini-key"])
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        assert db.get_setting("gemini_api_key") == ""

    res = runner.invoke(app, ["config", "--gemini-model", "gemini-test-model"])
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        assert db.get_setting("gemini_model") == "gemini-test-model"


def test_cli_add_no_gemini_flag_skips_gemini_even_with_key_configured(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLNG", "--library", str(lib), "--no-download"],
    )
    with LibraryDB.open(lib) as db:
        with db.transaction():
            db.set_setting("gemini_api_key", "fake-key")

    ext = make_mp3(tmp_path / "Local Track.mp3")

    def _should_not_be_called(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("Gemini must not be called when --no-gemini is passed")

    with patch("playlist_sync.enrich.resolve_batches", side_effect=_should_not_be_called), patch(
        "playlist_sync.enrich.query_gemini_batch", side_effect=_should_not_be_called
    ), patch("playlist_sync.enrich.search_musicbrainz", return_value=[]):
        res = runner.invoke(app, ["add", str(ext), "--no-gemini"])
    assert res.exit_code == 0, res.output

    with LibraryDB.open(lib) as db:
        track = db.find_tracks("Local Track")[0]
        assert track["enrichment_status"] == "fallback_only"


def test_cli_review_accept_merges_unknown_gemini_fields_with_current_tags(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLGEM", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Gemini Song.mp3")

    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id="yt_gem",
                file_path="Gemini Song.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Gemini Song",
                album="Kept Album",
                release_year=2015,
                genres=["Indie"],
                enrichment_status="pending_review",
                enrichment_confidence=0.4,
            )
            db.replace_pending_candidates(
                tid,
                [
                    {
                        "provider": "gemini",
                        "mb_recording_id": None,
                        "mb_release_id": None,
                        "candidate_title": "Real Title",
                        "candidate_artist": "Real Artist",
                        # No album/year supplied by Gemini: acceptance should keep the current ones.
                        "candidate_album": None,
                        "candidate_genres": ["Pop"],
                        "candidate_year": None,
                        "candidate_duration_sec": None,
                        "cover_art_url": None,
                        "score": 0.4,
                        "score_breakdown": {"model": "gemini-test", "self_reported": True},
                    }
                ],
            )

    with patch("playlist_sync.cli.resolve_cover_art", return_value=None):
        res = runner.invoke(app, ["review"], input="1\n", env={"COLUMNS": "220"})
    assert res.exit_code == 0, res.output
    assert (
        "[1] Title: Real Title | Artist: Real Artist | Album: - | Genres: Pop "
        "| Year: - | Provider: gemini | Score: 0.40 (unverified) | Dur: ?"
    ) in " ".join(res.output.split())

    with LibraryDB.open(lib) as db:
        t = db.get_by_youtube_id("yt_gem")
        assert t["artist"] == "Real Artist"
        assert t["album"] == "Kept Album"  # merged, not cleared
        assert t["release_year"] == 2015  # merged, not cleared
        assert t["genres"] == ["Indie", "Pop"]
    tags = read_mp3_info(lib / "Gemini Song.mp3")
    assert tags["album"] == "Kept Album"


def test_cli_enrich_offline_marks_fallback_retry_and_next_enrich_retries_it(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLOFF", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Offline Track.mp3")
    with LibraryDB.open(lib) as db:
        with db.transaction():
            db.insert_track(
                youtube_id=None, file_path="Offline Track.mp3", source="manual",
                status="active", position=1,
            )

    with patch("playlist_sync.enrich.search_musicbrainz") as mb_mock:
        res = runner.invoke(app, ["enrich", "--offline"])
    assert res.exit_code == 0, res.output
    mb_mock.assert_not_called()
    assert "1 fallback (retry later)" in " ".join(res.output.split())
    assert read_mp3_info(lib / "Offline Track.mp3")["title"] == "Offline Track"
    with LibraryDB.open(lib) as db:
        assert db.list_tracks()[0]["enrichment_status"] == "fallback_retry"

    res_status = runner.invoke(app, ["status"])
    assert res_status.exit_code == 0, res_status.output
    assert "fallback retry" in res_status.output

    with patch("playlist_sync.enrich.search_musicbrainz", return_value=[]):
        res_online = runner.invoke(app, ["enrich", "--no-gemini"])
    assert res_online.exit_code == 0, res_online.output
    assert "1 fallback-only" in res_online.output
    with LibraryDB.open(lib) as db:
        t = db.list_tracks()[0]
        assert t["enrichment_status"] == "fallback_only"
        assert t["enrichment_error"] is None


def test_cli_review_displays_acoustid_plus_mb_and_passes_fallback_cover(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLAC", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Fingerprint Song.mp3")
    rg_cover = "https://coverartarchive.org/release-group/rg-ac-1/front-500"

    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id="yt_ac",
                file_path="Fingerprint Song.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Fingerprint Song",
                enrichment_status="pending_review",
                enrichment_confidence=0.78,
            )
            db.replace_pending_candidates(
                tid,
                [
                    {
                        "provider": "acoustid",
                        "mb_recording_id": "rec-ac-1",
                        "mb_release_id": "rel-ac-1",
                        "candidate_title": "Canonical Song",
                        "candidate_artist": "Canonical Artist",
                        "candidate_album": "Canonical Album",
                        "candidate_genres": ["Electronic"],
                        "candidate_year": 2019,
                        "candidate_duration_sec": 210.0,
                        "cover_art_url": "https://coverartarchive.org/release/rel-ac-1/front-500",
                        "score": 0.78,
                        "score_breakdown": {
                            "acoustid_score": 0.78,
                            "mb_enriched": True,
                            "fallback_cover_art_url": rg_cover,
                        },
                    }
                ],
            )

    with patch("playlist_sync.cli.resolve_cover_art", return_value=None) as cover_mock:
        res = runner.invoke(app, ["review"], input="1\n", env={"COLUMNS": "220"})

    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert (
        "[1] Title: Canonical Song | Artist: Canonical Artist | Album: Canonical Album "
        "| Genres: Electronic | Year: 2019 | Provider: acoustid+musicbrainz "
        "| Score: 0.78 | Dur: 3:30"
    ) in out
    assert cover_mock.call_args.kwargs["fallback_catalog_cover_url"] == rg_cover
    with LibraryDB.open(lib) as db:
        t = db.get_by_youtube_id("yt_ac")
        assert t["enrichment_source"] == "acoustid"
        assert t["enrichment_provenance"] == {
            "match": "acoustid",
            "providers": ["acoustid", "musicbrainz"],
            "fields": {
                "title": "musicbrainz",
                "artist": "musicbrainz",
                "album": "musicbrainz",
                "year": "musicbrainz",
                "genres": ["musicbrainz"],
                "cover": None,
            },
        }


def test_cli_tag_partial_edit_updates_only_modified_field_provenance(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLTAG", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Song.mp3")
    initial_prov = {
        "match": "musicbrainz",
        "providers": ["musicbrainz"],
        "fields": {
            "title": "musicbrainz",
            "artist": "musicbrainz",
            "album": "musicbrainz",
            "year": "musicbrainz",
            "genres": ["musicbrainz"],
            "cover": "musicbrainz",
        },
    }
    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id="yttag",
                file_path="Song.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Orig Title",
                artist="Orig Artist",
                album="Orig Album",
                genres=["Rock"],
                release_year=2020,
                enrichment_status="auto_tagged",
                enrichment_source="musicbrainz",
                enrichment_provenance=initial_prov,
            )

    # Lock-only does not overwrite provenance
    res_lock = runner.invoke(app, ["tag", "1", "--lock"])
    assert res_lock.exit_code == 0, res_lock.output
    with LibraryDB.open(lib) as db:
        t = db.get_track(tid)
        assert t["enrichment_source"] == "musicbrainz"
        assert t["enrichment_provenance"] == initial_prov

    # Editing just --title marks title as manual while preserving musicbrainz on other fields
    res_edit = runner.invoke(app, ["tag", "1", "--title", "Custom Title"])
    assert res_edit.exit_code == 0, res_edit.output
    with LibraryDB.open(lib) as db:
        t = db.get_track(tid)
        assert t["enrichment_source"] == "manual"
        assert t["enrichment_provenance"] == {
            "match": "manual",
            "providers": ["manual", "musicbrainz"],
            "fields": {
                "title": "manual",
                "artist": "musicbrainz",
                "album": "musicbrainz",
                "year": "musicbrainz",
                "genres": ["musicbrainz"],
                "cover": "musicbrainz",
            },
        }


def test_cli_enrich_fails_loudly_when_acoustid_key_set_without_fpcalc(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLNOFP", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Track.mp3")
    with LibraryDB.open(lib) as db:
        with db.transaction():
            db.set_setting("acoustid_api_key", "fake-acoustid-key")
            db.insert_track(
                youtube_id=None, file_path="Track.mp3", source="manual",
                status="active", position=1,
            )

    with patch("playlist_sync.enrich.shutil.which", return_value=None):
        res = runner.invoke(app, ["enrich", "--no-gemini"])

    assert res.exit_code == 1
    assert "fpcalc" in res.output

    # Offline mode still succeeds without AcoustID prerequisites
    with patch("playlist_sync.enrich.shutil.which", return_value=None):
        res_off = runner.invoke(app, ["enrich", "--offline"])
    assert res_off.exit_code == 0, res_off.output


def test_cli_enrich_logs_informative_progress_summary_and_log_file(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLLOG", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Noisy [red] Title.mp3")
    make_mp3(lib / "Review Candidate.mp3")
    make_mp3(lib / "Failing Track.mp3")

    with LibraryDB.open(lib) as db:
        with db.transaction():
            db.insert_track(
                youtube_id="yt1",
                file_path="Noisy [red] Title.mp3",
                source="youtube",
                status="active",
                position=1,
                raw_yt_title="Noisy [red] Title",
            )
            db.insert_track(
                youtube_id="yt2",
                file_path="Review Candidate.mp3",
                source="youtube",
                status="active",
                position=2,
                raw_yt_title="Review Candidate",
            )
            db.insert_track(
                youtube_id="yt3",
                file_path="Failing Track.mp3",
                source="youtube",
                status="active",
                position=3,
                raw_yt_title="Failing Track",
            )

    def _fake_mb(title: str, *_args, **_kwargs):  # type: ignore[no-untyped-def]
        if "Noisy" in title:
            return [
                {
                    "provider": "musicbrainz",
                    "mb_recording_id": "mb-1",
                    "mb_release_id": "rel-1",
                    "candidate_title": "Clean [Official] Song",
                    "candidate_artist": "Canonical Artist",
                    "candidate_album": "Studio Album",
                    "candidate_genres": ["Synthpop"],
                    "candidate_year": 2018,
                    "candidate_duration_sec": 3.0,
                    "cover_art_url": None,
                    "score": 0.94,
                    "score_breakdown": {
                        "field_sources": {
                            "title": "musicbrainz",
                            "artist": "musicbrainz",
                            "album": "musicbrainz",
                            "year": "musicbrainz",
                            "genres": ["musicbrainz"],
                        }
                    },
                }
            ]
        if "Review" in title:
            return [
                {
                    "provider": "musicbrainz",
                    "mb_recording_id": "mb-2",
                    "mb_release_id": None,
                    "candidate_title": "Proposed Review Song",
                    "candidate_artist": "Maybe Artist",
                    "candidate_album": None,
                    "candidate_genres": [],
                    "candidate_year": None,
                    "candidate_duration_sec": 3.0,
                    "cover_art_url": None,
                    "score": 0.75,
                    "score_breakdown": {"field_sources": {"title": "musicbrainz"}},
                }
            ]
        raise RuntimeError("MusicBrainz returned HTTP 503 after 1 attempt(s)")

    empty_sess = MagicMock()
    empty_sess.get.return_value = MagicMock(status_code=404, content=b"")
    with patch("playlist_sync.enrich.search_musicbrainz", side_effect=_fake_mb), patch(
        "playlist_sync.enrich.requests.Session", return_value=empty_sess
    ):
        res = runner.invoke(app, ["enrich", "--no-gemini"], env={"COLUMNS": "200"})

    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "Providers: AcoustID off | MusicBrainz on | Gemini off" in out
    assert "[musicbrainz 0.94] Canonical Artist — Clean [Official] Song (album, 2018, genres)" in out
    assert "[musicbrainz 0.75] Maybe Artist — Proposed Review Song (raw: Review Candidate)" in out
    assert "[mb:503] Failing Track" in out
    assert "Sources: 2 musicbrainz, 1 youtube" in out
    assert "Cover art: 0/3" in out

    log_text = (lib / ".playlist_sync.log").read_text(encoding="utf-8")
    assert "auto_tagged via musicbrainz" in log_text
    assert "pending_review" in log_text
    assert "fallback_retry" in log_text
    assert "Tier 1 cleaned:" not in log_text

    # With -v, debug logs are also recorded to .playlist_sync.log
    with patch("playlist_sync.enrich.search_musicbrainz", side_effect=_fake_mb), patch(
        "playlist_sync.enrich.requests.Session", return_value=empty_sess
    ):
        res_v = runner.invoke(app, ["-v", "enrich", "--no-gemini"], env={"COLUMNS": "200"})
    assert res_v.exit_code == 0, res_v.output
    log_text_v = (lib / ".playlist_sync.log").read_text(encoding="utf-8")
    assert "Tier 1 cleaned:" in log_text_v


def test_cli_tag_interactive_list_by_name_order_and_track_id(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLMTAG", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "First.mp3")
    make_mp3(lib / "Second.mp3")
    make_mp3(lib / "Third.mp3")

    prov = {
        "match": "musicbrainz",
        "providers": ["musicbrainz"],
        "fields": {
            "title": "musicbrainz",
            "artist": "musicbrainz",
            "album": "musicbrainz",
            "year": "musicbrainz",
            "genres": ["musicbrainz"],
            "cover": None,
        },
    }
    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid1 = db.insert_track(
                youtube_id="yt1",
                file_path="First.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Alpha Song",
                artist="Orig A",
                album="Orig Album",
                genres=["House"],
                release_year=2010,
                enrichment_status="pending_review",
                enrichment_source="musicbrainz",
                enrichment_provenance=prov,
            )
            db.replace_pending_candidates(
                tid1,
                [
                    {
                        "provider": "musicbrainz",
                        "mb_recording_id": "rec-1",
                        "mb_release_id": None,
                        "candidate_title": "Other",
                        "candidate_artist": "Other",
                        "candidate_album": None,
                        "candidate_genres": [],
                        "candidate_year": None,
                        "candidate_duration_sec": None,
                        "cover_art_url": None,
                        "score": 0.7,
                    }
                ],
            )
            tid2 = db.insert_track(
                youtube_id=None,
                file_path="Second.mp3",
                source="manual",
                status="active",
                position=2,
                title="Beta Song",
                artist="Orig B",
            )
            tid3 = db.insert_track(
                youtube_id=None,
                file_path="Third.mp3",
                source="manual",
                status="active",
                position=3,
                title="Gamma Song",
                artist="Orig C",
            )

    # Pass a mixed list: title name, order position, id:<num>, and a duplicate #id that deduplicates cleanly
    prompts = "\n".join(
        [
            # Track 1 (Alpha Song): edit Title and Year, keep Artist, Album, Genres
            "Alpha Fixed",
            "",
            "",
            "",
            "2012",
            # Track 2 (Pos 2): edit Artist and Genres, keep Title, blank Album and Year
            "",
            "Artist B",
            "",
            "Trance, Progressive",
            "",
            # Track 3 (id:<tid3>): edit Title and Album
            "Gamma Fixed",
            "",
            "Gamma LP",
            "",
            "2021",
        ]
    ) + "\n"

    res = runner.invoke(
        app,
        ["tag", "Alpha Song", "2", f"id:{tid3}", f"#{tid1}"],
        input=prompts,
    )
    assert res.exit_code == 0, res.output
    assert "Editing 3 track(s)" in res.output

    with LibraryDB.open(lib) as db:
        t1 = db.get_track(tid1)
        assert t1["title"] == "Alpha Fixed"
        assert t1["artist"] == "Orig A"
        assert t1["album"] == "Orig Album"
        assert t1["genres"] == ["House"]
        assert t1["release_year"] == 2012
        assert t1["tags_locked"] == 1
        assert t1["enrichment_status"] == "reviewed"
        assert t1["enrichment_source"] == "manual"
        assert t1["enrichment_provenance"]["fields"] == {
            "title": "manual",
            "artist": "musicbrainz",
            "album": "musicbrainz",
            "year": "manual",
            "genres": ["musicbrainz"],
            "cover": None,
        }
        assert db.get_pending_reviews() == []

        t2 = db.get_track(tid2)
        assert t2["title"] == "Beta Song"
        assert t2["artist"] == "Artist B"
        assert t2["genres"] == ["Trance", "Progressive"]
        assert t2["tags_locked"] == 1

        t3 = db.get_track(tid3)
        assert t3["title"] == "Gamma Fixed"
        assert t3["album"] == "Gamma LP"
        assert t3["release_year"] == 2021
        assert t3["tags_locked"] == 1

    info1 = read_mp3_info(lib / "First.mp3")
    assert info1["title"] == "Alpha Fixed"
    assert info1["release_year"] == 2012
    info2 = read_mp3_info(lib / "Second.mp3")
    assert info2["artist"] == "Artist B"
    assert info2["genres"] == ["Trance", "Progressive"]
    info3 = read_mp3_info(lib / "Third.mp3")
    assert info3["title"] == "Gamma Fixed"
    assert info3["album"] == "Gamma LP"
    assert info3["release_year"] == 2021


def test_cli_tag_comma_list_all_matches_and_batch_flags(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLBTAG", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "One.mp3")
    make_mp3(lib / "Two.mp3")

    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid1 = db.insert_track(
                youtube_id=None,
                file_path="One.mp3",
                source="manual",
                status="active",
                position=1,
                title="Morrison One",
                release_year=2007,
            )
            tid2 = db.insert_track(
                youtube_id=None,
                file_path="Two.mp3",
                source="manual",
                status="active",
                position=2,
                title="Morrison Two",
                release_year=2008,
            )

    # Multi-match 'a' selects all matching tracks in batch flag mode
    res = runner.invoke(app, ["tag", "Morrison", "--genre", "Progressive House"], input="a\n")
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        assert db.get_track(tid1)["genres"] == ["Progressive House"]
        assert db.get_track(tid2)["genres"] == ["Progressive House"]
    # Existing release_year on MP3 is preserved even when --year is omitted
    assert read_mp3_info(lib / "One.mp3")["release_year"] == 2007
    assert read_mp3_info(lib / "Two.mp3")["release_year"] == 2008

    # Comma-separated string of position and #id works too
    res_unlock = runner.invoke(app, ["tag", f"1, #{tid2}", "--unlock"])
    assert res_unlock.exit_code == 0, res_unlock.output
    with LibraryDB.open(lib) as db:
        assert db.get_track(tid1)["tags_locked"] == 0
        assert db.get_track(tid2)["tags_locked"] == 0


def test_cli_review_manual_edit_option_updates_and_preserves_year(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLREVE", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Hydrology.mp3")
    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id="yt_hyd",
                file_path="Hydrology.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Hydrology",
                artist="Glenn Morrison",
                release_year=2007,
                enrichment_status="pending_review",
                enrichment_confidence=0.8,
            )
            db.replace_pending_candidates(
                tid,
                [
                    {
                        "provider": "musicbrainz",
                        "mb_recording_id": "rec-h",
                        "mb_release_id": None,
                        "candidate_title": "Hydrology",
                        "candidate_artist": "Glenn Morrison",
                        "candidate_album": None,
                        "candidate_genres": [],
                        "candidate_year": 2007,
                        "candidate_duration_sec": None,
                        "cover_art_url": None,
                        "score": 0.8,
                    }
                ],
            )

    prompts = "e\nHydrology (Original Mix)\nGlenn Morrison\nHydrology EP\nProgressive House\n\n"
    res = runner.invoke(app, ["review"], input=prompts)
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        t = db.get_track(tid)
        assert t["title"] == "Hydrology (Original Mix)"
        assert t["album"] == "Hydrology EP"
        assert t["genres"] == ["Progressive House"]
        assert t["release_year"] == 2007
        assert t["tags_locked"] == 1
    assert read_mp3_info(lib / "Hydrology.mp3")["release_year"] == 2007


def test_cli_review_manual_edit_option_updates_year(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLREVEY", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Hydrology.mp3")
    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id="yt_hyd_y",
                file_path="Hydrology.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Hydrology",
                artist="Glenn Morrison",
                release_year=2007,
                enrichment_status="pending_review",
                enrichment_confidence=0.8,
            )
            db.replace_pending_candidates(
                tid,
                [
                    {
                        "provider": "musicbrainz",
                        "mb_recording_id": "rec-hy",
                        "mb_release_id": None,
                        "candidate_title": "Hydrology",
                        "candidate_artist": "Glenn Morrison",
                        "candidate_album": None,
                        "candidate_genres": [],
                        "candidate_year": 2007,
                        "candidate_duration_sec": None,
                        "cover_art_url": None,
                        "score": 0.8,
                    }
                ],
            )

    prompts = "e\nHydrology (Original Mix)\nGlenn Morrison\nHydrology EP\nProgressive House\n2008\n"
    res = runner.invoke(app, ["review"], input=prompts)
    assert res.exit_code == 0, res.output
    with LibraryDB.open(lib) as db:
        t = db.get_track(tid)
        assert t["release_year"] == 2008
        assert t["tags_locked"] == 1
    assert read_mp3_info(lib / "Hydrology.mp3")["release_year"] == 2008


def test_cli_enrich_missing_art_backfills_only_missing_and_validates_flags(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    from conftest import make_jpeg_bytes
    from playlist_sync.tagging import write_mp3_tags

    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLART", "--library", str(lib), "--no-download"],
    )
    p1 = make_mp3(lib / "Locked YT.mp3")
    write_mp3_tags(p1, title="Keep Me", artist="Keep Artist")
    p2 = make_mp3(lib / "Already Art.mp3")
    write_mp3_tags(p2, title="Has Art", cover_bytes=make_jpeg_bytes(200, 200))

    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid1 = db.insert_track(
                youtube_id="yt_art1",
                file_path="Locked YT.mp3",
                source="youtube",
                status="active",
                position=1,
                title="Keep Me",
                artist="Keep Artist",
                enrichment_status="reviewed",
                tags_locked=1,
            )
            db.insert_track(
                youtube_id="yt_art2",
                file_path="Already Art.mp3",
                source="youtube",
                status="active",
                position=2,
                title="Has Art",
                enrichment_status="auto_tagged",
            )

    res_bad1 = runner.invoke(app, ["enrich", "--no-musicbrainz"])
    assert res_bad1.exit_code == 1
    res_bad2 = runner.invoke(app, ["enrich", "--missing-art", "--offline"])
    assert res_bad2.exit_code == 1

    yt_art = make_jpeg_bytes(1280, 720, color=(15, 160, 210))
    sess = MagicMock()

    def _get(url: str, **_kwargs) -> MagicMock:  # type: ignore[no-untyped-def]
        if url == "https://i.ytimg.com/vi/yt_art1/maxresdefault.jpg":
            return MagicMock(status_code=200, content=yt_art)
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get
    with patch("playlist_sync.enrich.requests.Session", return_value=sess):
        res = runner.invoke(app, ["enrich", "--missing-art", "--no-musicbrainz"])

    assert res.exit_code == 0, res.output
    assert "1 cover(s) added (1 YouTube)" in " ".join(res.output.split())
    tags1 = read_mp3_info(p1)
    assert tags1["has_art"] is True
    assert tags1["title"] == "Keep Me"
    with LibraryDB.open(lib) as db:
        row1 = db.get_track(tid1)
        assert row1["raw_yt_thumbnail"] == "https://i.ytimg.com/vi/yt_art1/maxresdefault.jpg"
        assert row1["tags_locked"] == 1
        assert row1["enrichment_provenance"]["fields"]["cover"] == "youtube"

    # Re-running reports nothing left to backfill
    res_again = runner.invoke(app, ["enrich", "--missing-art", "--no-musicbrainz"])
    assert res_again.exit_code == 0, res_again.output
    assert "already have cover art" in res_again.output


def test_cli_enrich_force_review_flag(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    runner.invoke(
        app,
        ["init", "--playlist-url", "https://www.youtube.com/playlist?list=PLFR", "--library", str(lib), "--no-download"],
    )
    make_mp3(lib / "Artist - Exact Hit.mp3")
    with LibraryDB.open(lib) as db:
        with db.transaction():
            tid = db.insert_track(
                youtube_id=None,
                file_path="Artist - Exact Hit.mp3",
                source="manual",
                status="active",
                position=1,
                title="Exact Hit",
                artist="Artist",
            )

    res_bad = runner.invoke(app, ["enrich", "--missing-art", "--force-review"])
    assert res_bad.exit_code == 1

    mb_resp = MagicMock(
        status_code=200,
        json=lambda: {
            "recordings": [
                {
                    "id": "rec-fr-1",
                    "title": "Exact Hit",
                    "artist-credit": [{"artist": {"name": "Artist"}}],
                    "releases": [
                        {
                            "id": "rel-fr-1",
                            "title": "Exact Album",
                            "status": "Official",
                            "date": "2021-01-01",
                        }
                    ],
                }
            ]
        },
    )
    sess = MagicMock()
    sess.get.side_effect = lambda url, **_kw: mb_resp if "musicbrainz.org" in url else MagicMock(status_code=404, content=b"")

    with patch("playlist_sync.enrich.requests.Session", return_value=sess), patch(
        "playlist_sync.enrich._mb_limiter.wait"
    ):
        res = runner.invoke(app, ["enrich", "--no-gemini", "--force-review"])

    assert res.exit_code == 0, res.output
    assert "1 pending review" in res.output
    with LibraryDB.open(lib) as db:
        row = db.get_track(tid)
        assert row["enrichment_status"] == "pending_review"
        reviews = db.get_pending_reviews()
        assert len(reviews) == 1
        assert reviews[0]["candidates"][0]["candidate_title"] == "Exact Hit"





