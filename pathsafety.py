#!/usr/bin/env python3
"""Path and user-input safety helpers (WADF: validate external input)."""

from __future__ import annotations

from pathlib import Path

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".wmv", ".flv"}
AUDIO_EXTENSIONS = {".wav"}
SUBTITLE_EXTENSIONS = {".srt"}


def safe_resolve(path: str | Path) -> Path:
    """Resolve a user-supplied path and reject obviously unsafe values."""
    if path is None:
        raise ValueError("Ruta vacía.")
    text = str(path).strip()
    if not text:
        raise ValueError("Ruta vacía.")
    if "\x00" in text:
        raise ValueError("Ruta inválida.")
    resolved = Path(text).expanduser().resolve()
    return resolved


def require_file(path: str | Path, *, allowed_suffixes: set[str] | None = None) -> Path:
    resolved = safe_resolve(path)
    if not resolved.is_file():
        raise FileNotFoundError(f"Archivo no encontrado: {resolved}")
    if allowed_suffixes is not None and resolved.suffix.lower() not in allowed_suffixes:
        raise ValueError(
            f"Tipo de archivo no permitido ({resolved.suffix}). "
            f"Permitidos: {', '.join(sorted(allowed_suffixes))}"
        )
    return resolved


def require_dir(path: str | Path) -> Path:
    resolved = safe_resolve(path)
    if not resolved.is_dir():
        raise FileNotFoundError(f"Carpeta no encontrada: {resolved}")
    return resolved


def user_facing_error(exc: BaseException, *, limit: int = 500) -> str:
    """Return a message safe to show in the UI (no huge traces)."""
    text = str(exc).strip() or exc.__class__.__name__
    # Drop very long ffmpeg dumps for the popup; keep a readable tail.
    if len(text) > limit:
        text = text[: limit - 20].rstrip() + "\n… (mensaje truncado)"
    return text
