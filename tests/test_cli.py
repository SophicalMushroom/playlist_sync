"""End-to-end Typer CLI tests using CliRunner."""

from __future__ import annotations

from pathlib import Path
from typing import Callable
from unittest.mock import patch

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
    m3u = (lib / "Playlist.m3u8").read_text(encoding="utf-8")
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

    with patch("playlist_sync.cli.download_cover_art", return_value=None):
        res = runner.invoke(app, ["review"], input="1\n")
    assert res.exit_code == 0, res.output

    with LibraryDB.open(lib) as db:
        t = db.get_by_youtube_id("yt_rev")
        assert t["artist"] == "True Artist"
        assert t["album"] == "True Album"
        assert t["genres"] == ["Indie", "Pop"]
        assert t["enrichment_status"] == "reviewed"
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

