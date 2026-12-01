"""Shared CLI output helpers for tests."""

from __future__ import annotations

import re

_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from Rich/Typer CLI output."""
    return _ANSI_ESCAPE_RE.sub('', text)
