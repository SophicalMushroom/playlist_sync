"""Configuration, library path discovery, Syncthing ignore rules, and logging."""

from __future__ import annotations

import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import typer
from rich.logging import RichHandler

DB_FILENAME = ".playlist_sync.db"
PLAYLIST_FILENAME = "MasterPlaylist.m3u8"
LOG_FILENAME = ".playlist_sync.log"
STIGNORE_FILENAME = ".stignore"
TEMP_DIRNAME = ".playlist_sync_tmp"
APP_NAME = "playlist-sync"
ENV_LIBRARY = "PLAYLIST_SYNC_LIBRARY"

STIGNORE_PATTERNS = (
    ".playlist_sync.db*",
    ".playlist_sync.log*",
    ".playlist_sync_tmp/",
)


def mask_secret(value: Optional[str]) -> str:
    """Mask a secret for display (e.g. in `config` output); never log/print the raw value."""
    if not value:
        return ""
    if len(value) <= 4:
        return "*" * len(value)
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


def _pointer_file() -> Path:
    return Path(typer.get_app_dir(APP_NAME)) / "config.json"


def save_default_library(library_path: Path) -> None:
    """Persist the default library root so commands work from any working directory."""
    pointer = _pointer_file()
    pointer.parent.mkdir(parents=True, exist_ok=True)
    tmp = pointer.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"default_library": str(library_path.resolve())}, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, pointer)


def load_default_library() -> Optional[Path]:
    """Return the saved default library directory if configured."""
    pointer = _pointer_file()
    if not pointer.exists():
        return None
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
        raw = data.get("default_library")
        return Path(raw) if raw else None
    except Exception:
        return None


def resolve_library_path(library: Optional[Path] = None) -> Path:
    """Locate an initialized library directory containing .playlist_sync.db.

    Resolution order:
      1. Explicit --library option
      2. PLAYLIST_SYNC_LIBRARY environment variable
      3. Current working directory
      4. Saved default library pointer
    """
    candidates: list[tuple[str, Path]] = []
    if library is not None:
        p = Path(library).expanduser().resolve()
        if not (p / DB_FILENAME).exists():
            raise FileNotFoundError(
                f"No {DB_FILENAME} found in {p}. Run 'playlist-sync init' or 'playlist-sync migrate' first."
            )
        return p

    env_val = os.environ.get(ENV_LIBRARY)
    if env_val:
        candidates.append((f"${ENV_LIBRARY}", Path(env_val).expanduser().resolve()))

    candidates.append(("current directory", Path.cwd().resolve()))

    saved = load_default_library()
    if saved is not None:
        candidates.append(("saved default", saved.resolve()))

    for _label, path in candidates:
        if (path / DB_FILENAME).exists():
            return path

    checked = ", ".join(f"{label} ({p})" for label, p in candidates)
    raise FileNotFoundError(
        f"Could not find {DB_FILENAME} (checked {checked}). "
        "Pass --library <path>, or run 'playlist-sync init' / 'playlist-sync migrate'."
    )


def ensure_stignore(library_path: Path) -> bool:
    """Ensure Syncthing .stignore excludes internal SQLite, log, and temp files.

    Returns True if the file was created or modified.
    """
    stignore_path = library_path / STIGNORE_FILENAME
    existing_lines: list[str] = []
    if stignore_path.exists():
        existing_lines = stignore_path.read_text(encoding="utf-8").splitlines()

    existing_set = {line.strip() for line in existing_lines if line.strip()}
    missing = [pat for pat in STIGNORE_PATTERNS if pat not in existing_set]
    if not missing:
        return False

    new_lines = list(existing_lines)
    if new_lines and new_lines[-1].strip():
        new_lines.append("")
    if "# playlist-sync internal files" not in existing_set:
        new_lines.append("# playlist-sync internal files")
    new_lines.extend(missing)
    content = "\n".join(new_lines) + "\n"

    tmp = stignore_path.with_suffix(".tmp")
    tmp.write_bytes(content.encode("utf-8"))
    os.replace(tmp, stignore_path)
    return True


def configure_logging(
    library_path: Optional[Path] = None, verbose: bool = False
) -> logging.Logger:
    """Configure clean Rich console logging and optional rotating file logging."""
    logger = logging.getLogger("playlist_sync")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.propagate = False

    console_handler = RichHandler(
        level=logging.DEBUG if verbose else logging.WARNING,
        show_time=verbose,
        show_path=verbose,
        rich_tracebacks=verbose,
        markup=False,
    )
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(console_handler)

    if library_path is not None and library_path.exists():
        log_path = library_path / LOG_FILENAME
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=512 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        logger.addHandler(file_handler)

    return logger
