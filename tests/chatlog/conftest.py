"""Shared fixtures for chatlog_core / chatlog_mcp tests."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).resolve().parent / "fixtures"

import pytest  # noqa: E402


@pytest.fixture
def world(tmp_path, request):
    """``(settings, core, service)`` over the multi-user world of ``archive.build_world``.

    Mark a test with ``@pytest.mark.env(NAME="value")`` to change settings.
    """
    from chatlog_core.service import ChatlogService
    from tests.chatlog.archive import build_world

    marker = request.node.get_closest_marker("env")
    settings, core = build_world(tmp_path, **(marker.kwargs if marker else {}))
    try:
        yield settings, core, ChatlogService(core.store, core.policy, core.state, settings)
    finally:
        core.close()


def pytest_configure(config):
    config.addinivalue_line("markers", "env(**values): CHATLOG_* settings for the world fixture")
