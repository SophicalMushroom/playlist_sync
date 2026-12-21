"""Typer CLI entry point for playlist-sync."""

from __future__ import annotations

import logging
import shutil
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

import typer
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

from playlist_sync import __version__
from playlist_sync.cleaning import (
    clean_artist_and_title,
    format_artist_tag,
    normalize_genres,
    sanitize_filename,
    sanitize_metadata_text,
    unique_filename,
)
from playlist_sync.config import (
    PLAYLIST_FILENAME,
    TEMP_DIRNAME,
    configure_logging,
    ensure_stignore,
    mask_secret,
    resolve_library_path,
    save_default_library,
)
from playlist_sync.db import DEFAULT_MUSICBRAINZ_ATTEMPTS, LibraryDB
from playlist_sync.enrich import (
    AcoustIDSetupError,
    backfill_missing_cover_art,
    build_provenance,
    enrich_tracks_batch,
    merge_genre_sources,
    resolve_cover_art,
    resolve_cover_art_with_source,
    validate_acoustid_setup,
)
from playlist_sync.export import execute_export_plan, prepare_export_plan
from playlist_sync.gemini import DEFAULT_GEMINI_MODEL
from playlist_sync.migrate import execute_migration_plan, prepare_migration_plan
from playlist_sync.playlist import refresh_anchors, write_m3u8
from playlist_sync.sync import _scan_disk_mp3s, execute_sync_plan, prepare_sync_plan
from playlist_sync.tagging import read_mp3_info, write_mp3_tags

app = typer.Typer(
    name="playlist-sync",
    help="Manage a local MP3 master library synced from a YouTube playlist.",
    no_args_is_help=True,
    invoke_without_command=True,
    rich_markup_mode="rich",
)
console = Console()
logger = logging.getLogger("playlist_sync.cli")
_DEFAULT_RESOLVE_COVER_ART = resolve_cover_art


def _existing_field_sources(track: dict[str, Any], mp3_info: dict[str, Any]) -> dict[str, Any]:
    """Return existing per-field sources for a track, inferring from track/MP3 if absent."""
    prov = track.get("enrichment_provenance")
    if isinstance(prov, dict) and isinstance(prov.get("fields"), dict):
        return dict(prov["fields"])
    default_src = "youtube" if track.get("source") == "youtube" else "existing_tags"
    return {
        "title": default_src if (track.get("title") or mp3_info.get("title")) else None,
        "artist": default_src if (track.get("artist") or mp3_info.get("artist")) else None,
        "album": default_src if (track.get("album") or mp3_info.get("album")) else None,
        "year": default_src if (track.get("release_year") or mp3_info.get("release_year")) else None,
        "genres": [default_src] if (track.get("genres") or mp3_info.get("genres")) else [],
        "cover": "existing_tags" if mp3_info.get("has_art") else None,
    }


def _open_db(ctx: typer.Context) -> LibraryDB:
    obj = ctx.obj or {}
    try:
        lib = resolve_library_path(obj.get("library"))
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)
    configure_logging(lib, verbose=bool(obj.get("verbose")))
    return LibraryDB.open(lib)


def _notify_pending_reviews(db: LibraryDB) -> None:
    pending = db.count_stats().get("pending_review", 0)
    if pending > 0:
        console.print(
            Panel(
                f"[bold yellow]{pending} track(s) need metadata review.[/bold yellow] "
                "Run [bold]playlist-sync review[/bold] to approve or edit matches.",
                border_style="yellow",
                expand=False,
            )
        )


def _print_match_table(query: str, matches: list[dict[str, Any]]) -> None:
    table = Table(title=f"Multiple matches for '{query}'", box=box.SIMPLE)
    table.add_column("#", style="cyan", justify="right")
    table.add_column("ID", style="dim", justify="right")
    table.add_column("Pos", justify="right")
    table.add_column("Title", style="bold")
    table.add_column("Artist")
    table.add_column("Status")
    for idx, t in enumerate(matches, start=1):
        table.add_row(
            str(idx),
            f"#{t['id']}",
            str(t["position"] or "-"),
            t.get("title") or t.get("file_path") or "",
            t.get("artist") or "",
            f"{t['source']}/{t['status']}",
        )
    console.print(table)


def _resolve_single_track(
    db: LibraryDB, query: str, *, include_removed: bool = False
) -> dict[str, Any]:
    matches = db.find_tracks(query, include_removed=include_removed)
    if not matches:
        console.print(f"[red]No track found matching:[/red] {query}")
        raise typer.Exit(code=1)
    if len(matches) == 1:
        return matches[0]

    _print_match_table(query, matches)
    choice = IntPrompt.ask(
        "Select match number (0 to cancel)",
        default=0,
        console=console,
    )
    if choice < 1 or choice > len(matches):
        raise typer.Abort()
    return matches[choice - 1]


def _expand_song_queries(db: LibraryDB, queries: list[str]) -> list[str]:
    expanded: list[str] = []
    for raw in queries:
        q = raw.strip()
        if not q:
            continue
        if "," in q and not db.find_tracks(q):
            parts = [part.strip() for part in q.split(",") if part.strip()]
            if parts:
                expanded.extend(parts)
                continue
        expanded.append(q)
    return expanded


def _resolve_tracks(
    db: LibraryDB, queries: list[str], *, include_removed: bool = False
) -> list[dict[str, Any]]:
    expanded = _expand_song_queries(db, queries)
    if not expanded:
        console.print("[red]Provide at least one song name, position, or #id.[/red]")
        raise typer.Exit(code=1)

    resolved: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for query in expanded:
        matches = db.find_tracks(query, include_removed=include_removed)
        if not matches:
            console.print(f"[red]No track found matching:[/red] {query}")
            raise typer.Exit(code=1)
        if len(matches) == 1:
            selected = [matches[0]]
        else:
            _print_match_table(query, matches)
            while True:
                raw_choice = (
                    Prompt.ask(
                        "Select match number, 'a' for all, or 0 to cancel",
                        default="0",
                        console=console,
                    )
                    .strip()
                    .lower()
                )
                if raw_choice in {"a", "all"}:
                    selected = matches
                    break
                if raw_choice.isdigit():
                    num = int(raw_choice)
                    if num == 0:
                        raise typer.Abort()
                    if 1 <= num <= len(matches):
                        selected = [matches[num - 1]]
                        break
                console.print(f"[yellow]Enter 1-{len(matches)}, 'a' for all, or 0 to cancel.[/yellow]")
        for t in selected:
            tid = int(t["id"])
            if tid not in seen_ids:
                seen_ids.add(tid)
                resolved.append(t)
    return resolved


def _print_bullet_section(title: str, items: list[str], style: str = "cyan") -> None:
    if not items:
        return
    console.print(f"\n[bold {style}]{title} ({len(items)}):[/bold {style}]")
    for item in items:
        console.print(f"  [dim]•[/dim] {item}")


def _format_artist_title(artist: Optional[str], title: Optional[str], fallback: str) -> str:
    if artist and title:
        return f"{artist} — {title}"
    return title or fallback


def _build_enrich_ui_callbacks(total: int) -> tuple[
    Callable[[dict[str, Any], str], None],
    Callable[[str, dict[str, Any]], None],
    dict[str, Any],
]:
    """Build Rich console progress/phase callbacks and a shared stats container for batch enrichment."""
    counts: dict[str, int] = {
        "auto_tagged": 0,
        "pending_review": 0,
        "fallback_only": 0,
        "fallback_retry": 0,
        "error": 0,
        "skipped_locked": 0,
    }
    summary: dict[str, Any] = {"counts": counts}
    seen = 0

    def _progress(track: dict[str, Any], status: str) -> None:
        nonlocal seen
        seen += 1
        counts[status] = counts.get(status, 0) + 1
        meta = track.get("_enrichment") or {}
        raw_label = meta.get("raw_label") or track.get("title") or track.get("file_path") or f"#{track['id']}"
        badge = {
            "auto_tagged": "[green]auto[/green]",
            "pending_review": "[yellow]review[/yellow]",
            "fallback_only": "[dim]fallback[/dim]",
            "fallback_retry": "[yellow]retry[/yellow]",
            "error": "[red]error[/red]",
            "skipped_locked": "[dim]locked[/dim]",
        }.get(status, escape(status))

        if status == "auto_tagged":
            display = _format_artist_title(track.get("artist"), track.get("title"), raw_label)
            src = meta.get("source_label") or track.get("enrichment_source") or "?"
            score = meta.get("score")
            src_tag = f"{src} {score:.2f}" if score is not None else src
            fields: list[str] = []
            if meta.get("has_album"):
                fields.append("album")
            if meta.get("has_year") and track.get("release_year"):
                fields.append(str(track["release_year"]))
            if meta.get("has_genres"):
                fields.append("genres")
            cov = meta.get("cover_source")
            if cov == "musicbrainz":
                fields.append("art:mb")
            elif cov == "youtube":
                fields.append("art:yt")
            elif cov == "existing_tags":
                fields.append("art:kept")
            suffix = f" [dim]({escape(', '.join(fields))})[/dim]" if fields else ""
            console.print(
                f"  {escape(f'[{seen}/{total}]')} {badge}   [cyan]{escape(f'[{src_tag}]')}[/cyan] {escape(display)}{suffix}"
            )
            return

        if status == "pending_review":
            prop_src = meta.get("proposed_source") or meta.get("source_label") or "?"
            prop_score = (
                meta.get("proposed_score")
                if meta.get("proposed_score") is not None
                else meta.get("score")
            )
            src_tag = f"{prop_src} {prop_score:.2f}" if prop_score is not None else prop_src
            proposed_display = _format_artist_title(
                meta.get("proposed_artist"), meta.get("proposed_title"), raw_label
            )
            raw_suffix = (
                f" [dim](raw: {escape(raw_label)})[/dim]"
                if meta.get("proposed_title")
                and proposed_display.casefold() != raw_label.casefold()
                else ""
            )
            console.print(
                f"  {escape(f'[{seen}/{total}]')} {badge} [cyan]{escape(f'[{src_tag}]')}[/cyan] {escape(proposed_display)}{raw_suffix}"
            )
            return

        if status in ("fallback_retry", "fallback_only"):
            reasons = meta.get("reasons") or (["no_match"] if status == "fallback_only" else [])
            reason_tag = f"[dim]{escape('[' + ', '.join(reasons) + ']')}[/dim] " if reasons else ""
            display = _format_artist_title(track.get("artist"), track.get("title"), raw_label)
            pad = "  " if status == "fallback_retry" else ""
            console.print(
                f"  {escape(f'[{seen}/{total}]')} {badge}{pad} {reason_tag}{escape(display)}"
            )
            return

        if status == "error":
            reasons = meta.get("reasons") or []
            reason_tag = f"[red]{escape('[' + ', '.join(reasons) + ']')}[/red] " if reasons else ""
            console.print(
                f"  {escape(f'[{seen}/{total}]')} {badge}  {reason_tag}{escape(raw_label)}"
            )
            return

        console.print(f"  {escape(f'[{seen}/{total}]')} {badge} [dim]{escape(raw_label)}[/dim]")

    def _phase(event: str, info: dict[str, Any]) -> None:
        if event == "run_start":
            if info.get("offline"):
                console.print(
                    "[dim]Providers: offline mode (local/YouTube fallback tags; marked fallback_retry)[/dim]"
                )
            else:
                acoustid_str = "on" if info.get("acoustid_enabled") else "off"
                gem_str = (
                    f"on ({info['gemini_model']})" if info.get("gemini_enabled") else "off"
                )
                console.print(
                    f"[dim]Providers: AcoustID {acoustid_str} | MusicBrainz on | "
                    f"Gemini {escape(gem_str)} | batch={info['chunk_size']}[/dim]"
                )
        elif event == "chunk_start" and info.get("total_chunks", 0) > 1:
            console.print(
                f"\n[dim]── Batch {info['chunk']}/{info['total_chunks']} "
                f"(tracks {info['start']}–{info['end']}) ──[/dim]"
            )
        elif event == "gemini_start":
            console.print(
                f"  [dim]Querying Gemini ({escape(info['model'])}) for {info['count']} track(s)…[/dim]"
            )
        elif event == "gemini_done":
            parts = [f"{info['matches']} match(es)", f"{info['not_found']} not found"]
            if info.get("failed"):
                parts.append(f"{info['failed']} failed")
            console.print(f"  [dim]Gemini batch: {', '.join(parts)}[/dim]")
        elif event == "chunk_done" and info.get("total_chunks", 0) > 1:
            console.print(
                f"  [dim]Batch {info['chunk']}/{info['total_chunks']} saved ({info['elapsed_sec']:.1f}s)[/dim]"
            )
        elif event == "run_done":
            summary.update(info)

    return _progress, _phase, summary


def _print_enrich_summary(summary: dict[str, Any]) -> None:
    """Print provider breakdown, cover art coverage, elapsed time, and tripped breakers."""
    source_counts = summary.get("source_counts") or {}
    if source_counts:
        ordered = sorted(source_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        src_str = ", ".join(f"{cnt} {name}" for name, cnt in ordered)
        console.print(f"[dim]Sources: {escape(src_str)}[/dim]")

    cover_counts = summary.get("cover_counts") or {}
    processed = sum(
        cnt
        for k, cnt in (summary.get("counts") or {}).items()
        if k not in ("error", "skipped_locked")
    )
    if processed:
        mb_cov = cover_counts.get("musicbrainz", 0)
        yt_cov = cover_counts.get("youtube", 0)
        kept_cov = cover_counts.get("existing_tags", 0)
        attached = mb_cov + yt_cov + kept_cov
        cov_parts: list[str] = []
        if mb_cov:
            cov_parts.append(f"{mb_cov} MusicBrainz")
        if yt_cov:
            cov_parts.append(f"{yt_cov} YouTube")
        if kept_cov:
            cov_parts.append(f"{kept_cov} existing")
        cov_detail = f" ({', '.join(cov_parts)})" if cov_parts else ""
        elapsed = summary.get("elapsed_sec")
        elapsed_str = f" | Elapsed: {elapsed:.1f}s" if elapsed is not None else ""
        console.print(
            f"[dim]Cover art: {attached}/{processed}{cov_detail}{elapsed_str}[/dim]"
        )

    breakers = summary.get("breakers_tripped") or {}
    if breakers:
        breaker_str = "; ".join(f"{name} ({reason})" for name, reason in breakers.items())
        console.print(f"[yellow]Circuit breakers opened:[/yellow] {escape(breaker_str)}")


@app.callback()
def main_callback(
    ctx: typer.Context,
    library: Optional[Path] = typer.Option(
        None, "--library", "-l", help="Path to the master Songs directory."
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Show detailed debug logs in the console (info/debug trail is saved to .playlist_sync.log).",
    ),
    version: bool = typer.Option(
        False, "--version", help="Show version and exit.", is_eager=True
    ),
) -> None:
    """Global options for playlist-sync."""
    if version:
        console.print(f"playlist-sync {__version__}")
        raise typer.Exit()
    ctx.obj = {"library": library, "verbose": verbose}
    configure_logging(library if library and library.exists() else None, verbose=verbose)


@app.command()
def init(
    ctx: typer.Context,
    playlist_url: str = typer.Option(..., "--playlist-url", help="YouTube playlist URL to track."),
    library: Optional[Path] = typer.Option(
        None, "--library", "-l", help="Directory where MP3 files and library DB will live."
    ),
    cookies_browser: str = typer.Option(
        "firefox", "--cookies-browser", help="Browser for yt-dlp cookies (e.g. firefox, chrome, none)."
    ),
    no_download: bool = typer.Option(
        False, "--no-download", help="Initialize DB and .stignore without downloading tracks yet."
    ),
    no_enrich: bool = typer.Option(
        False, "--no-enrich", help="Skip MusicBrainz metadata enrichment during initial sync."
    ),
    no_gemini: bool = typer.Option(
        False, "--no-gemini", help="Disable Gemini fallback enrichment for this run, even if a key is configured."
    ),
    force_review: bool = typer.Option(
        False, "--force-review", help="Send all enriched tracks to review instead of auto-tagging or fallback-only."
    ),
) -> None:
    """Initialize a new master library and perform the initial playlist sync."""
    lib_arg = library or (ctx.obj or {}).get("library")
    if lib_arg is None:
        console.print("[red]Error:[/red] --library is required for init.")
        raise typer.Exit(code=1)

    lib_path = Path(lib_arg).expanduser().resolve()
    try:
        db = LibraryDB.init_new(lib_path, playlist_url, cookies_browser=cookies_browser)
    except FileExistsError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)

    with db:
        ensure_stignore(lib_path)
        write_m3u8(db)
        save_default_library(lib_path)
        configure_logging(lib_path, verbose=bool((ctx.obj or {}).get("verbose")))
        console.print(f"[green]Initialized library[/green] at [bold]{lib_path}[/bold]")

        if no_download:
            return

        console.print("Fetching playlist from YouTube…")
        plan = prepare_sync_plan(db)
        console.print(f"Downloading [bold]{len(plan.to_download)}[/bold] track(s)…")
        try:
            result = execute_sync_plan(
                db,
                plan,
                enrich_new=not no_enrich,
                use_gemini=not no_gemini,
                force_review=force_review,
                progress_cb=lambda i, n, t: console.print(f"  [cyan][{i}/{n}][/cyan] {t}"),
            )
        except AcoustIDSetupError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=1)
        _print_bullet_section("Downloaded", result.added, "green")
        _print_bullet_section("Errors", result.errors, "red")
        _notify_pending_reviews(db)


@app.command()
def migrate(
    ctx: typer.Context,
    legacy_metadata: Path = typer.Option(
        Path("metadata.json"), "--legacy-metadata", help="Path to legacy metadata.json."
    ),
    library: Optional[Path] = typer.Option(
        None, "--library", "-l", help="Optional override for library directory path."
    ),
    cookies_browser: str = typer.Option(
        "firefox", "--cookies-browser", help="Default browser for yt-dlp cookies."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview migration changes without touching files."
    ),
) -> None:
    """Migrate a legacy metadata.json + numbered MP3 library to SQLite and MasterPlaylist.m3u8."""
    lib_override = library or (ctx.obj or {}).get("library")
    try:
        plan = prepare_migration_plan(
            legacy_metadata.expanduser().resolve(),
            library_override=lib_override,
        )
    except Exception as exc:
        console.print(f"[red]Migration failed:[/red] {exc}")
        raise typer.Exit(code=1)

    console.print(f"Library : [bold]{plan.library_path}[/bold]")
    console.print(f"Playlist: {plan.playlist_url}")
    console.print(f"Tracked : [green]{len(plan.entries)}[/green] song(s)")
    console.print(f"Renames : [cyan]{len(plan.renames)}[/cyan] file(s) to unprefix")
    if plan.missing_on_disk:
        console.print(f"[yellow]Missing on disk ({len(plan.missing_on_disk)}):[/yellow] {', '.join(plan.missing_on_disk[:5])}")
    if plan.extra_on_disk:
        console.print(f"[yellow]Untracked MP3s ({len(plan.extra_on_disk)}):[/yellow] will be adopted on next sync")

    if dry_run:
        console.print("\n[dim][Dry run — sample unprefix renames][/dim]")
        for old_n, new_n in plan.renames[:10]:
            console.print(f"  {old_n}  [dim]→[/dim]  {new_n}")
        if len(plan.renames) > 10:
            console.print(f"  [dim]… and {len(plan.renames) - 10} more[/dim]")
        return

    stats = execute_migration_plan(
        legacy_metadata.expanduser().resolve(),
        plan,
        cookies_browser=cookies_browser,
    )
    console.print(
        f"\n[bold green]Migration complete![/bold green] "
        f"Migrated {stats['migrated']} track(s), unprefixed {stats['renamed']} file(s), "
        f"and generated {PLAYLIST_FILENAME} + .stignore."
    )
    console.print(
        "Next: run [bold]playlist-sync doctor[/bold] to verify, or "
        "[bold]playlist-sync enrich --limit 100[/bold] to populate Artist/Album/Genre/Cover Art."
    )


@app.command()
def sync(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without modifying anything."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    force_orphan: bool = typer.Option(
        False, "--force-orphan", help="Allow orphaning even if playlist fetch drops sharply."
    ),
    no_enrich: bool = typer.Option(False, "--no-enrich", help="Skip MusicBrainz enrichment for new tracks."),
    no_gemini: bool = typer.Option(
        False, "--no-gemini", help="Disable Gemini fallback enrichment for this run, even if a key is configured."
    ),
    force_review: bool = typer.Option(
        False, "--force-review", help="Send all enriched tracks to review instead of auto-tagging or fallback-only."
    ),
    skip_youtube: bool = typer.Option(
        False, "--skip-youtube", help="Only reconcile local disk drops/deletes and regenerate MasterPlaylist.m3u8."
    ),
) -> None:
    """Sync local Explorer drops/deletes and YouTube playlist updates into SQLite and MasterPlaylist.m3u8."""
    with _open_db(ctx) as db:
        if not skip_youtube:
            console.print("Fetching playlist from YouTube…")
        try:
            plan = prepare_sync_plan(
                db, force_orphan=force_orphan, skip_youtube=skip_youtube
            )
        except Exception as exc:
            console.print(f"[red]Sync aborted:[/red] {exc}")
            raise typer.Exit(code=1)

        _print_bullet_section(
            "Self-healed disk renames",
            [f"{o} → {n}" for _tid, o, n in plan.renamed_on_disk],
            "blue",
        )
        _print_bullet_section(
            "Adopt new local MP3s",
            [d["rel_path"] for d in plan.to_adopt],
            "green",
        )
        _print_bullet_section(
            "Mark removed (deleted from disk, will NOT re-download)",
            [t.get("title") or t.get("file_path") or f"#{t['id']}" for t in plan.disk_removed],
            "yellow",
        )
        _print_bullet_section(
            "Download from YouTube",
            [e["title"] for e in plan.to_download],
            "green",
        )
        _print_bullet_section(
            "Reactivate in playlist",
            [t.get("title") or t.get("file_path") or f"#{t['id']}" for t in plan.to_reactivate],
            "cyan",
        )
        _print_bullet_section(
            "Mark orphaned (removed from YouTube, kept locally)",
            [t.get("title") or t.get("file_path") or f"#{t['id']}" for t in plan.to_orphan],
            "yellow",
        )

        if plan.reupload_warnings:
            console.print("\n[bold yellow]Possible re-uploads of orphaned tracks:[/bold yellow]")
            for yt_t, old_t in plan.reupload_warnings:
                console.print(f"  [yellow]![/yellow] '{yt_t}' looks similar to orphaned '{old_t}'")

        if not plan.has_changes:
            # Keep MasterPlaylist.m3u8 in sync with YouTube order even if track set didn't change
            if not dry_run:
                from playlist_sync.sync import _apply_playlist_ordering
                if plan.playlist_entries:
                    _apply_playlist_ordering(db, plan.playlist_entries)
                write_m3u8(db)
            console.print("\n[green]Already up to date.[/green]")
            _notify_pending_reviews(db)
            return

        if dry_run:
            console.print("\n[dim][Dry run — no changes were made][/dim]")
            return

        if not yes:
            console.print()
            if not Confirm.ask("Apply these changes?", default=True, console=console):
                raise typer.Abort()

        console.print("\nApplying sync…")
        try:
            result = execute_sync_plan(
                db,
                plan,
                enrich_new=not no_enrich,
                use_gemini=not no_gemini,
                force_review=force_review,
                progress_cb=lambda i, n, t: console.print(f"  [cyan][{i}/{n}][/cyan] Downloading: {t}"),
            )
        except AcoustIDSetupError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=1)

        console.print(
            f"\n[bold green]Sync finished:[/bold green] "
            f"+{len(result.added)} downloaded, "
            f"+{len(result.adopted)} adopted, "
            f"{len(result.reactivated)} reactivated, "
            f"{len(result.orphaned)} orphaned, "
            f"{len(result.removed)} removed."
        )
        _print_bullet_section("Errors", result.errors, "red")
        _notify_pending_reviews(db)


def _run_missing_art_backfill(
    db: LibraryDB,
    *,
    limit: Optional[int],
    use_musicbrainz: bool,
) -> None:
    tracks = db.list_tracks(statuses=("active", "orphaned"))
    queue: list[dict[str, Any]] = []
    for t in tracks:
        rel_path = t.get("file_path")
        if not rel_path:
            continue
        mp3_path = db.library_path / rel_path
        if not mp3_path.exists():
            continue
        if not read_mp3_info(mp3_path).get("has_art"):
            queue.append(t)
            if limit is not None and len(queue) >= limit:
                break

    if not queue:
        console.print("[green]All tracked MP3s already have cover art.[/green]")
        return

    total = len(queue)
    console.print(
        f"Backfilling cover art for [bold]{total}[/bold] track(s)… (Ctrl+C anytime to stop safely)"
    )
    mb_str = "on" if use_musicbrainz else "off"
    console.print(f"[dim]Cover sources: MusicBrainz CAA {mb_str} | YouTube thumbnail fallback on[/dim]")

    seen = 0
    summary: dict[str, Any] = {}

    def _progress(track: dict[str, Any], outcome: str) -> None:
        nonlocal seen
        seen += 1
        label = _format_artist_title(
            track.get("artist"),
            track.get("title"),
            track.get("file_path") or f"#{track['id']}",
        )
        badge = {
            "musicbrainz": "[green]art:mb[/green]  ",
            "youtube": "[cyan]art:yt[/cyan]  ",
            "existing_tags": "[dim]art:kept[/dim]",
            "none": "[dim]none[/dim]    ",
            "error": "[red]error[/red]   ",
        }.get(outcome, escape(outcome))
        if outcome == "error":
            reasons = (track.get("_enrichment") or {}).get("reasons") or []
            reason_tag = f"[red]{escape('[' + ', '.join(reasons) + ']')}[/red] " if reasons else ""
            console.print(f"  {escape(f'[{seen}/{total}]')} {badge} {reason_tag}{escape(label)}")
        else:
            console.print(f"  {escape(f'[{seen}/{total}]')} {badge} {escape(label)}")

    def _phase(event: str, info: dict[str, Any]) -> None:
        if event == "backfill_done":
            summary.update(info)

    try:
        backfill_missing_cover_art(
            db,
            queue,
            use_musicbrainz=use_musicbrainz,
            progress_cb=_progress,
            phase_cb=_phase,
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted — progress saved so far.[/yellow]")

    cov_counts = summary.get("cover_counts") or {}
    mb_cov = cov_counts.get("musicbrainz", 0)
    yt_cov = cov_counts.get("youtube", 0)
    none_cov = cov_counts.get("none", 0)
    err_cov = cov_counts.get("error", 0)
    added = mb_cov + yt_cov
    parts: list[str] = []
    if mb_cov:
        parts.append(f"{mb_cov} MusicBrainz")
    if yt_cov:
        parts.append(f"{yt_cov} YouTube")
    detail = f" ({', '.join(parts)})" if parts else ""
    elapsed = summary.get("elapsed_sec")
    elapsed_str = f" | Elapsed: {elapsed:.1f}s" if elapsed is not None else ""
    console.print(
        f"\nDone: [green]{added} cover(s) added[/green]{detail}, "
        f"{none_cov} not found, [red]{err_cov} error(s)[/red].{elapsed_str}"
    )
    breakers = summary.get("breakers_tripped") or {}
    if breakers:
        breaker_str = "; ".join(f"{name} ({reason})" for name, reason in breakers.items())
        console.print(f"[yellow]Circuit breakers opened:[/yellow] {escape(breaker_str)}")


@app.command()
def enrich(
    ctx: typer.Context,
    limit: Optional[int] = typer.Option(None, "--limit", "-n", help="Max number of tracks to enrich this run."),
    recheck_fallbacks: bool = typer.Option(
        False, "--recheck-fallbacks", help="Also retry tracks currently marked fallback_only."
    ),
    fetch_youtube: bool = typer.Option(
        True, "--fetch-youtube/--no-fetch-youtube", help="Fetch YouTube JSON metadata for tracks missing raw metadata."
    ),
    no_gemini: bool = typer.Option(
        False, "--no-gemini", help="Disable Gemini fallback enrichment for this run, even if a key is configured."
    ),
    offline: bool = typer.Option(
        False, "--offline", "--fallback-only",
        help="Skip online lookups (MusicBrainz/AcoustID/Gemini) and apply local/YouTube fallback tags marked for later retry.",
    ),
    missing_art: bool = typer.Option(
        False, "--missing-art",
        help="Backfill missing cover art (APIC) on existing MP3s without altering text tags or lock state.",
    ),
    no_musicbrainz: bool = typer.Option(
        False, "--no-musicbrainz",
        help="With --missing-art, skip MusicBrainz Cover Art Archive and fetch YouTube thumbnails directly.",
    ),
    force_review: bool = typer.Option(
        False, "--force-review",
        help="Send all enriched tracks to review instead of auto-tagging or fallback-only.",
    ),
) -> None:
    """Populate ID3 Artist, Title, Album, genres, and Cover Art for pending tracks.

    Prints active providers, batch milestones, and per-track match source, score, and retry/review reasons. Full decision details are written to .playlist_sync.log (pass -v to also stream debug logs to the console).
    """
    if no_musicbrainz and not missing_art:
        console.print("[red]Error:[/red] --no-musicbrainz can only be used with --missing-art.")
        raise typer.Exit(code=1)
    if missing_art and offline:
        console.print("[red]Error:[/red] --missing-art requires network access and cannot be combined with --offline.")
        raise typer.Exit(code=1)
    if missing_art and force_review:
        console.print("[red]Error:[/red] --force-review cannot be combined with --missing-art.")
        raise typer.Exit(code=1)

    with _open_db(ctx) as db:
        if missing_art:
            _run_missing_art_backfill(
                db,
                limit=limit,
                use_musicbrainz=not no_musicbrainz,
            )
            return

        tracks = db.list_tracks(statuses=("active", "orphaned"))
        target_statuses = (
            {"pending", "fallback_retry", "fallback_only"}
            if recheck_fallbacks
            else {"pending", "fallback_retry"}
        )
        queue = [
            t for t in tracks
            if not t.get("tags_locked") and t.get("enrichment_status") in target_statuses
        ]
        if limit is not None:
            queue = queue[:limit]

        if not queue:
            console.print("[green]No pending tracks to enrich.[/green]")
            _notify_pending_reviews(db)
            return

        console.print(f"Enriching [bold]{len(queue)}[/bold] track(s)… (Ctrl+C anytime to stop safely)")
        _progress, _phase, summary = _build_enrich_ui_callbacks(len(queue))

        if not offline:
            try:
                validate_acoustid_setup(db.get_setting("acoustid_api_key", "") or "")
            except AcoustIDSetupError as exc:
                console.print(f"[red]Error:[/red] {exc}")
                raise typer.Exit(code=1)

        try:
            enrich_tracks_batch(
                db,
                queue,
                fetch_yt_if_missing=fetch_youtube,
                use_gemini=not no_gemini,
                offline=offline,
                force_review=force_review,
                progress_cb=_progress,
                phase_cb=_phase,
            )
        except AcoustIDSetupError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=1)
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted — progress saved so far.[/yellow]")

        counts = summary["counts"]
        write_m3u8(db)
        console.print(
            f"\nDone: [green]{counts['auto_tagged']} auto-tagged[/green], "
            f"[yellow]{counts['pending_review']} pending review[/yellow], "
            f"{counts['fallback_only']} fallback-only, "
            f"[yellow]{counts['fallback_retry']} fallback (retry later)[/yellow], "
            f"[red]{counts['error']} error(s)[/red]."
        )
        _print_enrich_summary(summary)
        _notify_pending_reviews(db)


@app.command()
def review(ctx: typer.Context) -> None:
    """Interactively review uncertain metadata matches and lock accepted tags."""
    with _open_db(ctx) as db:
        pending = db.get_pending_reviews()
        if not pending:
            console.print("[green]No tracks pending review.[/green]")
            return

        console.print(f"Found [bold yellow]{len(pending)}[/bold yellow] track(s) needing review.\n")
        changed = False

        for idx, track in enumerate(pending, start=1):
            dur = track.get("duration_sec")
            dur_str = f"{int(dur // 60)}:{int(dur % 60):02d}" if dur else "?"
            console.print(
                Panel(
                    f"[bold]File:[/bold] {track.get('file_path')}\n"
                    f"[bold]Current:[/bold] {track.get('artist') or '(no artist)'} — {track.get('title') or ''}  "
                    f"[dim]({dur_str})[/dim]",
                    title=f"Review {idx}/{len(pending)}  (#{track['id']})",
                    border_style="cyan",
                )
            )

            cands = track.get("candidates", [])
            for c_idx, cand in enumerate(cands, start=1):
                cdur = cand.get("candidate_duration_sec")
                cdur_str = f"{int(cdur // 60)}:{int(cdur % 60):02d}" if cdur else "?"
                provider = cand.get("provider") or "?"
                breakdown = cand.get("score_breakdown") or {}
                provider_label = (
                    "acoustid+musicbrainz"
                    if provider == "acoustid" and breakdown.get("mb_enriched")
                    else "acoustid+gemini"
                    if provider == "acoustid" and breakdown.get("gemini_enriched")
                    else provider
                )
                score_label = (
                    f"Score: {cand['score']:.2f} (unverified)"
                    if provider == "gemini"
                    else f"Score: {cand['score']:.2f}"
                )
                console.print(
                    f"  [cyan][{c_idx}][/cyan] [dim]Title:[/dim] [bold]{cand.get('candidate_title') or '?'}[/bold] "
                    f"[dim]| Artist:[/dim] {cand.get('candidate_artist') or '?'} "
                    f"[dim]| Album: {cand.get('candidate_album') or '-'} "
                    f"| Genres: {', '.join(cand.get('candidate_genres') or []) or '-'} "
                    f"| Year: {cand.get('candidate_year') or '-'} "
                    f"| Provider: {provider_label} "
                    f"| {score_label} "
                    f"| Dur: {cdur_str}[/dim]"
                )

            console.print(
                "  [dim]Actions: number to accept, (e)dit manually, (k)eep current & lock, "
                "(r)eject match, (s)kip, (q)uit[/dim]"
            )
            choice = Prompt.ask("Choice", default="1" if cands else "s", console=console).strip().lower()

            if choice == "q":
                break
            if choice == "s":
                continue

            mp3_path = db.library_path / track["file_path"]

            if choice.isdigit() and 1 <= int(choice) <= len(cands):
                cand = cands[int(choice) - 1]
                cand_provider = cand["provider"]
                breakdown = cand.get("score_breakdown") or {}
                cand_fs = breakdown.get("field_sources") or {}
                default_cand_src = (
                    "musicbrainz"
                    if cand_provider == "acoustid" and breakdown.get("mb_enriched")
                    else cand_provider
                )
                mp3_info = read_mp3_info(mp3_path)
                prev_fields = _existing_field_sources(track, mp3_info)

                cand_title = sanitize_metadata_text(cand.get("candidate_title") or "")
                final_title = cand_title or (track.get("title") or "")
                title_src = (
                    (cand_fs.get("title") or default_cand_src)
                    if cand_title
                    else prev_fields.get("title")
                )

                cand_artist = sanitize_metadata_text(cand.get("candidate_artist") or "")
                final_artist = cand_artist or (track.get("artist") or "")
                artist_src = (
                    (cand_fs.get("artist") or default_cand_src)
                    if cand_artist
                    else prev_fields.get("artist")
                )

                # Merge unknown/missing candidate fields with current tags rather than clearing them.
                cand_album = sanitize_metadata_text(cand.get("candidate_album") or "")
                final_album = cand_album or (track.get("album") or "")
                album_src = (
                    (cand_fs.get("album") or default_cand_src)
                    if cand_album
                    else (prev_fields.get("album") if final_album else None)
                )

                final_genres, genre_sources = merge_genre_sources(
                    (
                        track.get("genres") or [],
                        prev_fields.get("genres")
                        or ("youtube" if track.get("source") == "youtube" else "existing_tags"),
                    ),
                    (
                        cand.get("candidate_genres") or [],
                        cand_fs.get("genres") or default_cand_src,
                    ),
                )

                cand_year = cand.get("candidate_year")
                final_year = cand_year or track.get("release_year")
                year_src = (
                    (cand_fs.get("year") or default_cand_src)
                    if cand_year
                    else (prev_fields.get("year") if final_year else None)
                )

                if resolve_cover_art is _DEFAULT_RESOLVE_COVER_ART:
                    cover, cover_source = resolve_cover_art_with_source(
                        mp3_info,
                        cand.get("cover_art_url"),
                        track.get("raw_yt_thumbnail"),
                        fallback_catalog_cover_url=breakdown.get("fallback_cover_art_url"),
                        youtube_id=track.get("youtube_id"),
                    )
                else:
                    cover = resolve_cover_art(
                        mp3_info,
                        cand.get("cover_art_url"),
                        track.get("raw_yt_thumbnail"),
                        fallback_catalog_cover_url=breakdown.get("fallback_cover_art_url"),
                        youtube_id=track.get("youtube_id"),
                    )
                    if mp3_info.get("has_art"):
                        cover_source = "existing_tags"
                    elif cover:
                        cover_source = (
                            "musicbrainz"
                            if (cand.get("cover_art_url") or breakdown.get("fallback_cover_art_url"))
                            else "youtube"
                        )
                    else:
                        cover_source = None

                gemini_model = breakdown.get("gemini_model") or (
                    breakdown.get("model") if cand_provider == "gemini" else None
                )
                provenance = build_provenance(
                    cand_provider,
                    {
                        "title": title_src if final_title else None,
                        "artist": artist_src if final_artist else None,
                        "album": album_src if final_album else None,
                        "year": year_src if final_year else None,
                        "genres": genre_sources,
                        "cover": cover_source,
                    },
                    extra_providers=breakdown.get("merged_providers"),
                    gemini_model=gemini_model,
                )

                write_mp3_tags(
                    mp3_path,
                    title=final_title,
                    artist=final_artist,
                    album=final_album,
                    genres=final_genres,
                    release_year=final_year,
                    cover_bytes=cover,
                    clear_blank_standard=True,
                )
                with db.transaction():
                    db.resolve_candidate(cand["id"], "accepted")
                    db.update_track(
                        track["id"],
                        title=final_title,
                        artist=final_artist or None,
                        album=final_album or None,
                        genres=final_genres,
                        release_year=final_year,
                        enrichment_status="reviewed",
                        enrichment_confidence=cand["score"],
                        enrichment_source=cand_provider,
                        enrichment_provenance=provenance,
                        tags_locked=1,
                    )
                changed = True
                console.print("[green]Accepted and locked.[/green]\n")

            elif choice == "e":
                edited = _prompt_manual_edit_fields(track, include_year=True)
                _apply_manual_tag_update(
                    db,
                    track,
                    mp3_path,
                    title=edited["title"],
                    artist=edited["artist"],
                    album=edited["album"],
                    genres=edited["genres"],
                    release_year=edited["year"],
                    year_set=True,
                    lock=True,
                    reject_pending=True,
                )
                changed = True
                console.print("[green]Saved and locked.[/green]\n")

            elif choice == "k":
                with db.transaction():
                    db.reject_all_pending_candidates(track["id"])
                    db.update_track(
                        track["id"],
                        enrichment_status="reviewed",
                        tags_locked=1,
                    )
                console.print("[green]Kept current tags and locked.[/green]\n")

            elif choice == "r":
                with db.transaction():
                    db.reject_all_pending_candidates(track["id"])
                    db.update_track(track["id"], enrichment_status="fallback_only")
                console.print("[dim]Rejected candidate(s).[/dim]\n")

        if changed:
            write_m3u8(db)


@app.command("list")
def list_cmd(
    ctx: typer.Context,
    source: Optional[str] = typer.Option(None, "--source", help="Filter by source: youtube or manual."),
    status: Optional[str] = typer.Option(None, "--status", help="Filter by status: active, orphaned, or removed."),
    search: Optional[str] = typer.Option(None, "--search", "-s", help="Case-insensitive substring search."),
    review_pending: bool = typer.Option(False, "--review-pending", help="Show only tracks needing metadata review."),
    limit: Optional[int] = typer.Option(None, "--limit", "-n", help="Limit rows displayed."),
) -> None:
    """List and search tracks in the library."""
    with _open_db(ctx) as db:
        statuses = (status,) if status else ("active", "orphaned")
        enrich_filter = "pending_review" if review_pending else None
        tracks = db.list_tracks(
            statuses=statuses,
            source=source,
            search=search,
            enrichment_status=enrich_filter,
        )
        if limit is not None:
            tracks = tracks[:limit]

        if not tracks:
            console.print("[dim]No matching tracks found.[/dim]")
            return

        table = Table(box=box.ROUNDED, show_lines=False)
        table.add_column("Pos", style="cyan", justify="right")
        table.add_column("Title", style="bold")
        table.add_column("Artist")
        table.add_column("Album")
        table.add_column("Genre")
        table.add_column("State")
        table.add_column("Tags")

        for t in tracks:
            state = f"{t['source']}" if t["status"] == "active" else f"{t['source']}/{t['status']}"
            tag_state = t["enrichment_status"]
            if t.get("tags_locked"):
                tag_state = f"{tag_state} (locked)"
            table.add_row(
                str(t["position"] or "-"),
                t.get("title") or Path(t.get("file_path") or "").stem,
                t.get("artist") or "",
                t.get("album") or "",
                ", ".join(t.get("genres") or []),
                state,
                tag_state,
            )

        console.print(table)
        console.print(f"[dim]Showing {len(tracks)} track(s).[/dim]")
        _notify_pending_reviews(db)


@app.command()
def add(
    ctx: typer.Context,
    files: list[Path] = typer.Argument(..., exists=True, help="One or more local .mp3 files to add."),
    after: Optional[str] = typer.Option(None, "--after", help="Insert right after the matching track."),
    at: Optional[int] = typer.Option(None, "--at", "-p", help="1-based position to insert at."),
    no_enrich: bool = typer.Option(False, "--no-enrich", help="Skip MusicBrainz metadata lookup."),
    no_gemini: bool = typer.Option(
        False, "--no-gemini", help="Disable Gemini fallback enrichment for this run, even if a key is configured."
    ),
    force_review: bool = typer.Option(
        False, "--force-review", help="Send all enriched tracks to review instead of auto-tagging or fallback-only."
    ),
) -> None:
    """Add one or more local MP3 files into the master library."""
    with _open_db(ctx) as db:
        if not no_enrich:
            try:
                validate_acoustid_setup(db.get_setting("acoustid_api_key", "") or "")
            except AcoustIDSetupError as exc:
                console.print(f"[red]Error:[/red] {exc}")
                raise typer.Exit(code=1)

        for f in files:
            if f.suffix.lower() != ".mp3":
                console.print(f"[red]Only .mp3 files are supported:[/red] {f}")
                raise typer.Exit(code=1)

        insert_idx: Optional[int] = None
        if after is not None and at is not None:
            console.print("[red]Use either --after or --at, not both.[/red]")
            raise typer.Exit(code=1)
        if after is not None:
            anchor_track = _resolve_single_track(db, after)
            insert_idx = (anchor_track["position"] or 1)
        elif at is not None:
            if at < 1:
                console.print("[red]--at position must be >= 1.[/red]")
                raise typer.Exit(code=1)
            insert_idx = at - 1

        taken_lower = db.all_file_paths_lower()
        today = date.today().isoformat()
        added_track_ids: list[int] = []

        for offset, src in enumerate(files):
            src_resolved = src.expanduser().resolve()
            if src_resolved.parent == db.library_path and db.get_by_file_path(src_resolved.name):
                console.print(f"[yellow]Already tracked, skipping:[/yellow] {src_resolved.name}")
                continue

            if src_resolved.parent == db.library_path:
                target_name = src_resolved.name
            else:
                target_name = unique_filename(
                    db.library_path,
                    sanitize_filename(src_resolved.stem),
                    taken_lower=taken_lower,
                )
                shutil.copy2(src_resolved, db.library_path / target_name)

            taken_lower.add(target_name.lower())
            dest_path = db.library_path / target_name
            info = read_mp3_info(dest_path)
            parsed = clean_artist_and_title(
                info.get("title") or src_resolved.stem,
                known_artist=info.get("artist"),
            )

            live_tracks = db.list_tracks(statuses=("active", "orphaned"))
            ordered_ids = [int(t["id"]) for t in live_tracks]

            with db.transaction():
                track_id = db.insert_track(
                    youtube_id=None,
                    file_path=target_name,
                    source="manual",
                    status="active",
                    position=None,
                    title=parsed.title,
                    artist=format_artist_tag(parsed.artists) or None,
                    album=info.get("album"),
                    genres=info.get("genres"),
                    release_year=info.get("release_year"),
                    duration_sec=info.get("duration_sec"),
                    enrichment_status="pending",
                    added_date=today,
                )
                write_mp3_tags(dest_path, source="manual")

                if insert_idx is not None:
                    pos_idx = min(insert_idx + offset, len(ordered_ids))
                    ordered_ids.insert(pos_idx, track_id)
                else:
                    ordered_ids.append(track_id)
                db.set_positions(ordered_ids)
                refresh_anchors(db)

            added_track_ids.append(track_id)
            updated = db.get_track(track_id)
            console.print(
                f"[green]Added[/green] [bold]{target_name}[/bold] at position [cyan]{updated['position']}[/cyan]."
            )

        pending_reviews = 0
        if not no_enrich and added_track_ids:
            rows = [r for r in (db.get_track(tid) for tid in added_track_ids) if r]
            console.print(f"\nEnriching [bold]{len(rows)}[/bold] added track(s)…")
            _progress, _phase, summary = _build_enrich_ui_callbacks(len(rows))
            try:
                statuses = enrich_tracks_batch(
                    db,
                    rows,
                    use_gemini=not no_gemini,
                    force_review=force_review,
                    progress_cb=_progress,
                    phase_cb=_phase,
                )
            except AcoustIDSetupError as exc:
                console.print(f"[red]Error:[/red] {exc}")
                raise typer.Exit(code=1)
            _print_enrich_summary(summary)
            pending_reviews = sum(1 for s in statuses.values() if s == "pending_review")

        write_m3u8(db)
        if pending_reviews:
            _notify_pending_reviews(db)


@app.command()
def move(
    ctx: typer.Context,
    song: str = typer.Argument(..., help="Track position, #id, youtube_id, or title substring."),
    to: Optional[int] = typer.Option(None, "--to", help="1-based target position."),
    after: Optional[str] = typer.Option(None, "--after", help="Place directly after matching track."),
    before: Optional[str] = typer.Option(None, "--before", help="Place directly before matching track."),
    top: bool = typer.Option(False, "--top", help="Move to position 1 (oldest)."),
    bottom: bool = typer.Option(False, "--bottom", help="Move to the end (newest)."),
) -> None:
    """Reorder a track in SQLite and MasterPlaylist.m3u8 without renaming files."""
    modes = sum(x is not None for x in (to, after, before)) + int(top) + int(bottom)
    if modes != 1:
        console.print("[red]Specify exactly one target: --to, --after, --before, --top, or --bottom.[/red]")
        raise typer.Exit(code=1)

    with _open_db(ctx) as db:
        target = _resolve_single_track(db, song)
        if target["source"] == "youtube" and target["status"] == "active":
            console.print(
                "[yellow]Note:[/yellow] This is an active YouTube track. Reordering it locally "
                "updates MasterPlaylist.m3u8 now, though YouTube playlist order wins on the next sync."
            )

        live = db.list_tracks(statuses=("active", "orphaned"))
        ordered_ids = [int(t["id"]) for t in live if t["id"] != target["id"]]

        if top:
            dest_idx = 0
        elif bottom:
            dest_idx = len(ordered_ids)
        elif to is not None:
            dest_idx = max(0, min(to - 1, len(ordered_ids)))
        else:
            ref_query = after if after is not None else before
            ref = _resolve_single_track(db, str(ref_query))
            if ref["id"] == target["id"]:
                console.print("[yellow]Track cannot be moved relative to itself.[/yellow]")
                raise typer.Exit(code=1)
            ref_idx = ordered_ids.index(int(ref["id"]))
            dest_idx = ref_idx + 1 if after is not None else ref_idx

        ordered_ids.insert(dest_idx, int(target["id"]))
        with db.transaction():
            db.set_positions(ordered_ids)
            refresh_anchors(db)

        write_m3u8(db)
        console.print(
            f"[green]Moved[/green] '{target.get('title') or target['file_path']}' "
            f"to position [cyan]{dest_idx + 1}[/cyan]."
        )


def _prompt_manual_edit_fields(
    track: dict[str, Any],
    *,
    title_default: Optional[str] = None,
    artist_default: Optional[str] = None,
    album_default: Optional[str] = None,
    genres_default: Optional[list[str]] = None,
    year_default: Optional[int] = None,
    include_year: bool = True,
) -> dict[str, Any]:
    new_title = Prompt.ask(
        "Title",
        default=title_default if title_default is not None else (track.get("title") or ""),
        console=console,
    )
    new_artist = Prompt.ask(
        "Artist",
        default=artist_default if artist_default is not None else (track.get("artist") or ""),
        console=console,
    )
    new_album = Prompt.ask(
        "Album",
        default=album_default if album_default is not None else (track.get("album") or ""),
        console=console,
    )
    base_genres = genres_default if genres_default is not None else (track.get("genres") or [])
    new_genres = normalize_genres(
        Prompt.ask(
            "Genres (comma-separated)",
            default=", ".join(base_genres),
            console=console,
        )
    )
    new_year: Optional[int] = track.get("release_year")
    if include_year:
        base_year = year_default if year_default is not None else track.get("release_year")
        while True:
            year_raw = Prompt.ask(
                "Year",
                default=str(base_year) if base_year is not None else "",
                console=console,
            ).strip()
            if not year_raw or year_raw == "-":
                new_year = None
                break
            if year_raw.isdigit() and 1000 <= int(year_raw) <= 9999:
                new_year = int(year_raw)
                break
            console.print("[yellow]Enter a 4-digit year (e.g. 2020), '-' to clear, or leave blank.[/yellow]")
    return {
        "title": new_title,
        "artist": new_artist,
        "album": new_album,
        "genres": new_genres,
        "year": new_year,
    }


def _apply_manual_tag_update(
    db: LibraryDB,
    track: dict[str, Any],
    mp3_path: Path,
    *,
    title: Optional[str] = None,
    artist: Optional[str] = None,
    album: Optional[str] = None,
    genres: Optional[list[str]] = None,
    release_year: Optional[int] = None,
    year_set: bool = False,
    cover_bytes: Optional[bytes] = None,
    lock: bool = True,
    reject_pending: bool = True,
) -> bool:
    edited_any = any(x is not None for x in (title, artist, album, genres, cover_bytes)) or year_set
    updates: dict[str, Any] = {"tags_locked": 1 if lock else 0}

    if edited_any:
        fields = _existing_field_sources(track, read_mp3_info(mp3_path))
        write_mp3_tags(
            mp3_path,
            title=title,
            artist=artist,
            album=album,
            genres=genres,
            release_year=release_year if year_set else track.get("release_year"),
            cover_bytes=cover_bytes,
            clear_blank_standard=True,
        )
        if title is not None:
            cleaned_title = title.strip() or None
            updates["title"] = cleaned_title
            fields["title"] = "manual" if cleaned_title else None
        if artist is not None:
            cleaned_artist = artist.strip() or None
            updates["artist"] = cleaned_artist
            fields["artist"] = "manual" if cleaned_artist else None
        if album is not None:
            cleaned_album = album.strip() or None
            updates["album"] = cleaned_album
            fields["album"] = "manual" if cleaned_album else None
        if genres is not None:
            updates["genres"] = genres
            fields["genres"] = ["manual"] if genres else []
        if year_set:
            updates["release_year"] = release_year
            fields["year"] = "manual" if release_year is not None else None
        if cover_bytes is not None:
            fields["cover"] = "manual"
        updates["enrichment_source"] = "manual"
        updates["enrichment_provenance"] = build_provenance("manual", fields)

    if lock:
        updates["enrichment_status"] = "reviewed"

    with db.transaction():
        if reject_pending and lock:
            db.reject_all_pending_candidates(track["id"])
        db.update_track(track["id"], **updates)

    return edited_any


@app.command()
def tag(
    ctx: typer.Context,
    songs: list[str] = typer.Argument(
        ...,
        help="One or more tracks by position (order), #id / id:<num>, youtube_id, or title/artist/filename substring.",
    ),
    title: Optional[str] = typer.Option(None, "--title", help="Set ID3 Title."),
    artist: Optional[str] = typer.Option(None, "--artist", help="Set ID3 Artist."),
    album: Optional[str] = typer.Option(None, "--album", help="Set ID3 Album."),
    genre: Optional[str] = typer.Option(
        None, "--genre", help="Set comma-separated ID3 genres (replaces existing genres)."
    ),
    year: Optional[int] = typer.Option(None, "--year", help="Set release year."),
    art: Optional[Path] = typer.Option(None, "--art", exists=True, help="Image file to embed as cover art."),
    lock: Optional[bool] = typer.Option(
        None,
        "--lock/--unlock",
        help="Lock or unlock tags against future auto-enrichment (default: lock when editing).",
    ),
    edit: bool = typer.Option(
        False,
        "--edit",
        "-e",
        help="Interactively prompt for tags like review edit mode (default when no tag/lock options are given).",
    ),
) -> None:
    """Edit ID3 metadata for one or more tracks (interactively or via flags) and lock/unlock them."""
    with _open_db(ctx) as db:
        tracks = _resolve_tracks(db, songs)
        any_field_flag = any(x is not None for x in (title, artist, album, genre, year, art))
        interactive = edit or (not any_field_flag and lock is None)
        effective_lock = True if lock is None else lock

        cover_bytes: Optional[bytes] = None
        if art is not None:
            from playlist_sync.tagging import crop_thumbnail_square
            cover_bytes = crop_thumbnail_square(art.read_bytes())
        genres_opt = normalize_genres(genre) if genre is not None else None

        for track in tracks:
            rel = track.get("file_path")
            if not rel or not (db.library_path / rel).exists():
                console.print(f"[red]MP3 file not found on disk for #{track['id']}:[/red] {rel or '(none)'}")
                raise typer.Exit(code=1)

        changed = False
        try:
            if interactive:
                console.print(
                    f"Editing [bold cyan]{len(tracks)}[/bold cyan] track(s). "
                    "[dim]Press Enter to keep current values.[/dim]\n"
                )
                for idx, track in enumerate(tracks, start=1):
                    mp3_path = db.library_path / track["file_path"]
                    dur = track.get("duration_sec")
                    dur_str = f"{int(dur // 60)}:{int(dur % 60):02d}" if dur else "?"
                    pos_str = f"Pos {track['position']}" if track.get("position") is not None else "Pos -"
                    console.print(
                        Panel(
                            f"[bold]File:[/bold] {track.get('file_path')}\n"
                            f"[bold]Current:[/bold] {track.get('artist') or '(no artist)'} — {track.get('title') or ''}  "
                            f"[dim]({dur_str})[/dim]\n"
                            f"[bold]Album:[/bold] {track.get('album') or '-'}  "
                            f"[bold]Genres:[/bold] {', '.join(track.get('genres') or []) or '-'}  "
                            f"[bold]Year:[/bold] {track.get('release_year') or '-'}",
                            title=f"Edit {idx}/{len(tracks)}  ({pos_str} | #{track['id']})",
                            border_style="cyan",
                        )
                    )
                    edited = _prompt_manual_edit_fields(
                        track,
                        title_default=title,
                        artist_default=artist,
                        album_default=album,
                        genres_default=genres_opt,
                        year_default=year,
                        include_year=True,
                    )
                    new_title = edited["title"]
                    new_artist = edited["artist"]
                    new_album = edited["album"]
                    new_genres = edited["genres"]
                    new_year = edited["year"]

                    title_arg = new_title if (title is not None or new_title.strip() != (track.get("title") or "").strip()) else None
                    artist_arg = new_artist if (artist is not None or new_artist.strip() != (track.get("artist") or "").strip()) else None
                    album_arg = new_album if (album is not None or new_album.strip() != (track.get("album") or "").strip()) else None
                    genres_arg = new_genres if (genres_opt is not None or new_genres != (track.get("genres") or [])) else None
                    year_changed = year is not None or new_year != track.get("release_year")

                    was_edited = _apply_manual_tag_update(
                        db,
                        track,
                        mp3_path,
                        title=title_arg,
                        artist=artist_arg,
                        album=album_arg,
                        genres=genres_arg,
                        release_year=new_year,
                        year_set=year_changed,
                        cover_bytes=cover_bytes,
                        lock=effective_lock,
                        reject_pending=True,
                    )
                    changed = changed or was_edited
                    state_label = "locked" if effective_lock else "unlocked"
                    if was_edited:
                        console.print(f"[green]Saved and {state_label}.[/green]\n")
                    else:
                        console.print(f"[green]Kept current tags ({state_label}).[/green]\n")
            else:
                for track in tracks:
                    mp3_path = db.library_path / track["file_path"]
                    was_edited = _apply_manual_tag_update(
                        db,
                        track,
                        mp3_path,
                        title=title,
                        artist=artist,
                        album=album,
                        genres=genres_opt,
                        release_year=year,
                        year_set=year is not None,
                        cover_bytes=cover_bytes,
                        lock=effective_lock,
                        reject_pending=True,
                    )
                    changed = changed or was_edited
                    console.print(
                        f"[green]Updated tags[/green] for '{track.get('file_path')}' "
                        f"({'locked' if effective_lock else 'unlocked'})."
                    )
        finally:
            if changed:
                write_m3u8(db)


@app.command()
def remove(
    ctx: typer.Context,
    song: str = typer.Argument(..., help="Track position, #id, youtube_id, or title substring."),
    keep_file: bool = typer.Option(
        False, "--keep-file", help="Remove from tracking/playlist without deleting the MP3 file."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Remove a track from the library (and mark its YouTube ID ignored so sync won't re-download it)."""
    with _open_db(ctx) as db:
        track = _resolve_single_track(db, song)
        rel_path = track.get("file_path")
        label = track.get("title") or rel_path or f"#{track['id']}"

        if not yes:
            action = "Un-track" if keep_file else f"Delete '{rel_path}' and mark removed"
            if not Confirm.ask(f"{action}?", default=False, console=console):
                raise typer.Abort()

        if not keep_file and rel_path:
            mp3_path = db.library_path / rel_path
            if mp3_path.exists():
                mp3_path.unlink()

        with db.transaction():
            db.update_track(
                track["id"],
                status="removed",
                position=None,
                file_path=None,
                removed_at=date.today().isoformat(),
            )
            refresh_anchors(db)

        write_m3u8(db)
        note = " (YouTube ID ignored for future syncs)" if track.get("youtube_id") else ""
        console.print(f"[green]Removed[/green] '{label}'{note}.")


@app.command()
def restore(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Removed track #id, youtube_id, or title substring."),
) -> None:
    """Allow a previously removed YouTube track to be re-downloaded on the next sync."""
    with _open_db(ctx) as db:
        matches = [
            t for t in db.find_tracks(query, include_removed=True)
            if t["status"] == "removed"
        ]
        if not matches:
            console.print(f"[red]No removed track found matching:[/red] {query}")
            raise typer.Exit(code=1)
        track = matches[0]
        if len(matches) > 1:
            console.print(f"[yellow]Multiple removed matches; restoring first:[/yellow] {track.get('title')}")

        with db.transaction():
            db.conn.execute("DELETE FROM tracks WHERE id = ?", (track["id"],))
        console.print(
            f"[green]Restored[/green] '{track.get('title') or track.get('youtube_id')}'. "
            "Run [bold]playlist-sync sync[/bold] to re-download it if still in your playlist."
        )


@app.command()
def export(
    ctx: typer.Context,
    target_dir: Path = typer.Argument(..., help="Destination directory (e.g. USB drive folder)."),
    numbered: bool = typer.Option(
        False, "--numbered", help="Prefix exported filenames with '00001 - ' for car/USB players."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview export actions without writing."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Mirror the library and MasterPlaylist.m3u8 to an external folder or USB stick."""
    with _open_db(ctx) as db:
        dest = target_dir.expanduser().resolve()
        try:
            plan = prepare_export_plan(db, dest, numbered=numbered)
        except FileNotFoundError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=1)

        _print_bullet_section("Will copy", [name for _s, name, _m in plan.to_copy], "green")
        _print_bullet_section(
            "Will rename", [f"{o} → {n}" for o, n in plan.to_rename], "cyan"
        )
        _print_bullet_section("Will delete", plan.to_delete, "yellow")
        console.print(f"\n[dim]{len(plan.skipped)} file(s) already up to date.[/dim]")

        if not plan.has_changes:
            if not dry_run:
                execute_export_plan(dest, plan)
            return

        if dry_run:
            console.print("[dim][Dry run — no changes were made][/dim]")
            return

        if not yes and not Confirm.ask(f"Apply export changes to {dest}?", default=True, console=console):
            raise typer.Abort()

        execute_export_plan(dest, plan)
        console.print(f"[bold green]Export complete[/bold green] → {dest}")


@app.command()
def status(ctx: typer.Context) -> None:
    """Show library statistics, configuration, and pending review alerts."""
    with _open_db(ctx) as db:
        stats = db.count_stats()
        settings = db.get_all_settings()
        last_run = db.conn.execute(
            "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()

        pending_line = f"[bold]Pending Enrich:[/bold] {stats['pending_enrich']}"
        if stats.get("fallback_retry", 0) > 0:
            pending_line += f" [yellow](+{stats['fallback_retry']} fallback retry)[/yellow]"
        lines = [
            f"[bold]Library Path :[/bold] {db.library_path}",
            f"[bold]Playlist URL :[/bold] {settings.get('playlist_url', '-')}",
            f"[bold]Cookies      :[/bold] {settings.get('cookies_browser', 'firefox')}",
            (
                f"[bold]Tracks       :[/bold] {stats['total']} active/orphaned "
                f"([green]{stats['youtube_active']} YouTube[/green], "
                f"[cyan]{stats['manual_active']} manual[/cyan], "
                f"[yellow]{stats['orphaned']} orphaned[/yellow], "
                f"[dim]{stats['removed']} removed[/dim])"
            ),
            pending_line,
        ]
        if last_run:
            lines.append(
                f"[bold]Last Sync    :[/bold] {last_run['finished_at']} "
                f"(+{last_run['added']} dl, +{last_run['adopted']} local, {last_run['errors']} err)"
            )
        console.print(Panel("\n".join(lines), title="playlist-sync status", border_style="cyan"))
        _notify_pending_reviews(db)


@app.command()
def doctor(
    ctx: typer.Context,
    fix: bool = typer.Option(False, "--fix", help="Automatically repair safe issues (ID3 tracking tags, .m3u8, .stignore, missing files)."),
) -> None:
    """Check library integrity (disk files, SQLite rows, ID3 tags, .m3u8, .stignore)."""
    with _open_db(ctx) as db:
        disk_mp3s = _scan_disk_mp3s(db.library_path)
        tracked = db.list_tracks(statuses=("active", "orphaned"))

        missing_files: list[dict[str, Any]] = []
        missing_yt_tags: list[tuple[dict[str, Any], Path]] = []
        matched_keys: set[str] = set()

        for t in tracked:
            rel = (t.get("file_path") or "").replace("\\", "/")
            key = rel.lower()
            if key not in disk_mp3s:
                missing_files.append(t)
                continue
            matched_keys.add(key)
            mp3_path = disk_mp3s[key]
            info = read_mp3_info(mp3_path)
            if t.get("youtube_id") and info.get("youtube_id") != t["youtube_id"]:
                missing_yt_tags.append((t, mp3_path))

        untracked = [p.name for k, p in disk_mp3s.items() if k not in matched_keys]
        stignore_missing = not (db.library_path / ".stignore").exists()
        m3u_missing = not (db.library_path / PLAYLIST_FILENAME).exists()
        stale_tmp = list((db.library_path / TEMP_DIRNAME).glob("*")) if (db.library_path / TEMP_DIRNAME).exists() else []

        console.print(f"Checked [bold]{len(tracked)}[/bold] tracked songs and [bold]{len(disk_mp3s)}[/bold] MP3 files on disk.")
        _print_bullet_section("Missing files on disk", [t.get("file_path") or f"#{t['id']}" for t in missing_files], "red")
        _print_bullet_section("Untracked MP3s (run 'sync' to adopt)", untracked, "yellow")
        _print_bullet_section("Tracks missing TXXX:youtube_id ID3 tag", [t["file_path"] for t, _p in missing_yt_tags], "yellow")
        if stignore_missing:
            console.print("[yellow]Missing .stignore file.[/yellow]")
        if m3u_missing:
            console.print(f"[yellow]Missing {PLAYLIST_FILENAME}.[/yellow]")
        if stale_tmp:
            console.print(f"[yellow]Stale temp files in {TEMP_DIRNAME}: {len(stale_tmp)}[/yellow]")

        issues = len(missing_files) + len(untracked) + len(missing_yt_tags) + int(stignore_missing) + int(m3u_missing) + len(stale_tmp)
        if issues == 0:
            console.print("[bold green]All checks passed![/bold green]")
            return

        if not fix:
            console.print("\nRun [bold]playlist-sync doctor --fix[/bold] to repair missing tags, files, .m3u8, and .stignore.")
            return

        with db.transaction():
            for t in missing_files:
                db.update_track(t["id"], status="removed", position=None, file_path=None, removed_at=date.today().isoformat())
            refresh_anchors(db)

        for t, mp3_path in missing_yt_tags:
            write_mp3_tags(mp3_path, youtube_id=t["youtube_id"], source=t["source"])

        for p in stale_tmp:
            p.unlink(missing_ok=True)
        tmp_dir = db.library_path / TEMP_DIRNAME
        if tmp_dir.exists() and not any(tmp_dir.iterdir()):
            tmp_dir.rmdir()

        ensure_stignore(db.library_path)
        write_m3u8(db)
        console.print("[bold green]Repairs applied.[/bold green]")
        if untracked:
            console.print("Run [bold]playlist-sync sync --skip-youtube[/bold] (or full [bold]sync[/bold]) to adopt untracked MP3s.")


@app.command()
def config(
    ctx: typer.Context,
    cookies_browser: Optional[str] = typer.Option(None, "--cookies-browser", help="Browser for yt-dlp cookies (e.g. firefox, chrome, none, or cookies.txt path)."),
    acoustid_key: Optional[str] = typer.Option(None, "--acoustid-key", help="Optional AcoustID API key for audio fingerprinting."),
    confidence_auto: Optional[float] = typer.Option(None, "--confidence-auto", help="Minimum score (0-1) to auto-tag."),
    confidence_review: Optional[float] = typer.Option(None, "--confidence-review", help="Minimum score (0-1) to queue for review."),
    musicbrainz_attempts: Optional[int] = typer.Option(
        None, "--musicbrainz-attempts", min=1,
        help="Maximum MusicBrainz requests per search, including retries on HTTP 503 (default: 1).",
    ),
    gemini_key: Optional[str] = typer.Option(
        None, "--gemini-key", help="Set the Gemini API key enabling optional fallback enrichment (stored as plaintext)."
    ),
    clear_gemini_key: bool = typer.Option(
        False, "--clear-gemini-key", help="Clear the configured Gemini API key, disabling Gemini fallback enrichment."
    ),
    gemini_model: Optional[str] = typer.Option(
        None, "--gemini-model", help=f"Gemini model to use for fallback enrichment (default: {DEFAULT_GEMINI_MODEL})."
    ),
    set_default: bool = typer.Option(False, "--set-default", help="Remember this library as the default path."),
) -> None:
    """View or update library configuration settings."""
    if gemini_key is not None and clear_gemini_key:
        console.print("[red]Use either --gemini-key or --clear-gemini-key, not both.[/red]")
        raise typer.Exit(code=1)

    with _open_db(ctx) as db:
        with db.transaction():
            if cookies_browser is not None:
                db.set_setting("cookies_browser", cookies_browser)
            if acoustid_key is not None:
                db.set_setting("acoustid_api_key", acoustid_key)
            if confidence_auto is not None:
                db.set_setting("confidence_auto", str(confidence_auto))
            if confidence_review is not None:
                db.set_setting("confidence_review", str(confidence_review))
            if musicbrainz_attempts is not None:
                db.set_setting("musicbrainz_attempts", str(musicbrainz_attempts))
            if gemini_key is not None:
                db.set_setting("gemini_api_key", gemini_key)
            if clear_gemini_key:
                db.set_setting("gemini_api_key", "")
            if gemini_model is not None:
                db.set_setting("gemini_model", gemini_model)
        if set_default:
            save_default_library(db.library_path)

        table = Table(title="Library Settings", box=box.SIMPLE)
        table.add_column("Key", style="cyan")
        table.add_column("Value")
        settings = db.get_all_settings()
        settings.setdefault("musicbrainz_attempts", str(DEFAULT_MUSICBRAINZ_ATTEMPTS))
        for k, v in sorted(settings.items()):
            display_value = mask_secret(v) if k == "gemini_api_key" else v
            table.add_row(k, display_value)
        console.print(table)


if __name__ == "__main__":
    app()
