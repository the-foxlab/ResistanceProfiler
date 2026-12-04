"""Shared HTTP/urllib mocking helpers for IO tests."""

from __future__ import annotations

import json
from unittest.mock import MagicMock


def mock_json_response(payload: object) -> MagicMock:
    """Return a context-manager mock for ``urllib.request.urlopen`` returning JSON *payload*."""
    body = json.dumps(payload).encode('utf-8')
    mock = MagicMock()
    mock.__enter__ = MagicMock(return_value=MagicMock(read=MagicMock(return_value=body)))
    mock.__exit__ = MagicMock(return_value=False)
    return mock
