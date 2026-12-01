"""Shared pytest fixtures for FabricGate tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def _isolated_board_db_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Empty session-scoped directory used to isolate user Board DB lookups."""
    return tmp_path_factory.mktemp("isolated-board-db")


@pytest.fixture(autouse=True)
def _isolate_user_board_db(
    _isolated_board_db_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep all tests independent of the host machine's ``~/.fabricgate/board-db/``.

    ``BoardDb.load()`` defaults to ``_DEFAULT_OFFICIAL`` and ``_DEFAULT_CUSTOM``
    (evaluated from ``Path.home()`` at import time). Pointing both to non-existent
    files inside an isolated temp directory ensures tests always fall back to the
    bundled ``official.yaml`` and never read a developer's local ``custom.yaml`` or
    ``official.yaml``. Tests that exercise user board-db loading override these
    attributes with their own ``monkeypatch.setattr`` (test bodies run after
    autouse fixtures, so their patch wins).
    """
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", _isolated_board_db_dir / "official.yaml")
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", _isolated_board_db_dir / "custom.yaml")
