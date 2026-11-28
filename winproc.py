#!/usr/bin/env python3
"""Helpers to run subprocesses without flashing console windows on Windows."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

_PATCHED = False


def hidden_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run that does not flash a console window on Windows."""
    if sys.platform == "win32":
        flags = kwargs.pop("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        kwargs["creationflags"] = flags
    return subprocess.run(*args, **kwargs)


def patch_subprocess_no_console() -> None:
    """Hide console windows for subprocess.run on Windows.

    FFmpeg/ffprobe are console apps; under pythonw each call otherwise pops a
    black window several times per second during dubbing/extraction.

    Only ``run`` is patched (not ``Popen``) so asyncio keeps working.
    """
    global _PATCHED
    if _PATCHED or sys.platform != "win32":
        return

    original_run = subprocess.run

    def run_hidden(*args: Any, **kwargs: Any):
        flags = kwargs.pop("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        kwargs["creationflags"] = flags
        return original_run(*args, **kwargs)

    subprocess.run = run_hidden  # type: ignore[assignment]
    _PATCHED = True
