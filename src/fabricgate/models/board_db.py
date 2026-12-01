"""Board DB model definitions.

Provides normalized lookup of FPGA boards by ``board_id`` or Vivado ``BOARDPART``.
Loads ``official.yaml`` (CLI bundle) and ``custom.yaml`` (user-managed) from
``~/.fabricgate/board-db/``, with custom entries taking precedence.
"""

from __future__ import annotations

import importlib.resources
import logging
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from fabricgate.models.common import DeviceFamily, FabricGateModel, load_yaml

__all__ = [
    "BoardDb",
    "BoardDbFile",
    "BoardEntry",
    "BoardInterface",
]

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------

_EXTRA_IGNORE = ConfigDict(strict=True, frozen=False, extra="ignore")


class BoardInterface(FabricGateModel):
    """Board DB のインターフェースエントリ."""

    model_config = _EXTRA_IGNORE

    type: str
    direction: Literal["tx", "rx", "inout"] | None = None
    count: int = Field(default=1, ge=0)
    source: Literal["vivado-boardstore", "manual", "community"] = "manual"


class BoardEntry(FabricGateModel):
    """Board DB の1ボードエントリ."""

    model_config = _EXTRA_IGNORE

    board_id: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    display_name: str
    vendor: str | None = None
    boardpart: str | None = None  # Vivado BOARDPART (Vivado 系のみ)
    device: str | None = None  # フルパートナンバー — generic-* では省略
    device_family: DeviceFamily  # e.g. "xczu7ev", "ice40up5k"; board ID form, as in manifests (#257)
    pynq_supported: bool = False
    virtual: bool = False  # True = CLI 生成の仮想ボード
    category: str | None = Field(
        default=None,
        pattern=r"^(generic|custom)$",
    )
    interfaces: list[BoardInterface] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_virtual_rules(self) -> BoardEntry:
        # VIRTUAL_CATEGORY_REQUIRED: virtual=True requires category
        if self.virtual and self.category is None:
            raise ValueError("Boards with virtual=True must specify category ('generic' or 'custom')")
        # GENERIC_NO_BOARDPART: generic category must not set boardpart
        if self.category == "generic" and self.boardpart is not None:
            raise ValueError("Boards with category='generic' cannot set boardpart")
        return self


# ---------------------------------------------------------------------------
# Internal per-file model
# ---------------------------------------------------------------------------


class BoardDbFile(BaseModel):
    """Single Board DB YAML file (official.yaml or custom.yaml)."""

    model_config = ConfigDict(extra="ignore")

    version: str = Field(
        default="fabricgate-boarddb/v1",
        pattern=r"^fabricgate-boarddb/v1$",
    )
    boards: list[BoardEntry]

    @model_validator(mode="after")
    def _validate_duplicate_board_ids(self) -> BoardDbFile:
        # DUPLICATE_BOARD_ID: disallow duplicate board_id within the same file
        seen: set[str] = set()
        for board in self.boards:
            if board.board_id in seen:
                raise ValueError(f"Duplicate board_id '{board.board_id}' in the same file")
            seen.add(board.board_id)
        return self


# ---------------------------------------------------------------------------
# Default paths
# ---------------------------------------------------------------------------

_DEFAULT_OFFICIAL = Path.home() / ".fabricgate" / "board-db" / "official.yaml"
_DEFAULT_CUSTOM = Path.home() / ".fabricgate" / "board-db" / "custom.yaml"


def _bundled_official() -> Traversable:
    """The official.yaml bundled with the package.

    Uses ``importlib.resources`` so it works correctly in both
    editable-install and zipped-wheel environments.
    """
    return importlib.resources.files("fabricgate.data") / "board-db" / "official.yaml"


def _parse_db_file(path: Traversable) -> list[BoardEntry]:
    """Parse a Board DB YAML file and return its board entries.

    A file that is not UTF-8, not YAML or breaks a Board DB rule raises a ``ValueError`` that starts with
    the file's path (an ``OSError`` already names it).
    """
    try:
        data: Any = load_yaml(path.read_text(encoding="utf-8"))
        return BoardDbFile.model_validate(data).boards
    except (ValueError, yaml.YAMLError) as exc:
        reason = str(exc)
    # Raised outside the except, so the error has no cause or context.
    raise ValueError(f"{path}: {reason}")


# ---------------------------------------------------------------------------
# BoardDb — merged resolver
# ---------------------------------------------------------------------------


def _strip_boardpart_version(boardpart: str) -> str:
    """``vendor:name:part:version`` から末尾の version を落とす."""
    return boardpart.rsplit(":", 1)[0]


class BoardDb:
    """Board DB resolver.

    Loads ``official.yaml`` and ``custom.yaml`` and provides lookup methods.
    Custom entries override official entries with the same ``board_id``.

    Usage::

        db = BoardDb.load()
        entry = db.lookup("zcu104")
        entry = db.lookup_by_boardpart("xilinx.com:zcu104:part0:1.1")
    """

    def __init__(self, boards: list[BoardEntry]) -> None:
        # BOARDPART_UNIQUE: disallow duplicate boardpart across the Board DB (load() checks earlier with file paths)
        seen_boardparts: set[str] = set()
        for board in boards:
            if board.boardpart is not None:
                if board.boardpart in seen_boardparts:
                    raise ValueError(f"Duplicate boardpart '{board.boardpart}' in Board DB")
                seen_boardparts.add(board.boardpart)
        self._boards = boards

    @classmethod
    def load(
        cls,
        official_path: Path | None = None,
        custom_path: Path | None = None,
    ) -> BoardDb:
        """Load the Board DB from official and/or custom YAML files.

        Resolution order for official.yaml:
        1. ``official_path`` if provided explicitly
        2. ``~/.fabricgate/board-db/official.yaml`` if it exists
        3. Bundled ``fabricgate/data/board-db/official.yaml`` (fallback)

        Missing custom.yaml is silently skipped.

        :param official_path: Override path to official.yaml
        :param custom_path: Path to custom.yaml
            (default: ``~/.fabricgate/board-db/custom.yaml``)
        """
        custom_path = custom_path if custom_path is not None else _DEFAULT_CUSTOM

        # Resolve official.yaml: explicit > user dir > bundled
        official: Traversable | None
        if official_path is not None:
            official = official_path if official_path.exists() else None
        elif _DEFAULT_OFFICIAL.exists():
            official = _DEFAULT_OFFICIAL
        else:
            official = _bundled_official()
        official_boards = _parse_db_file(official) if official is not None else []

        custom_boards: list[BoardEntry] = []
        if custom_path.exists():
            custom_boards = _parse_db_file(custom_path)

        # custom entries override official entries with the same board_id
        custom_ids = {b.board_id for b in custom_boards}
        official_boards = [b for b in official_boards if b.board_id not in custom_ids]

        # BOARDPART_UNIQUE, checked here where each board's file is known; custom.yaml last, so its path leads the error
        seen: dict[str, tuple[Traversable | None, BoardEntry]] = {}
        for path, boards in ((official, official_boards), (custom_path, custom_boards)):
            for board in boards:
                if board.boardpart is None:
                    continue
                if board.boardpart in seen:
                    first_path, first = seen[board.boardpart]
                    raise ValueError(
                        f"{path}: board '{board.board_id}' has duplicate boardpart '{board.boardpart}'"
                        f" (already defined by board '{first.board_id}' in {first_path})"
                    )
                seen[board.boardpart] = (path, board)
        return cls(boards=custom_boards + official_boards)

    def lookup(self, board_id: str) -> BoardEntry | None:
        """board_id からエントリを検索する."""
        for board in self._boards:
            if board.board_id == board_id:
                return board
        return None

    def lookup_by_boardpart(self, boardpart: str) -> BoardEntry | None:
        """Vivado BOARDPART 属性からエントリを検索する.

        完全一致を優先し、なければ末尾の board file version を無視した
        ``vendor:name:part`` で一意に一致するエントリを返す
        (``xilinx.com:zcu111:part0:1.2`` → ``...:1.4`` の登録に解決)。
        候補が複数なら曖昧として ``None``.
        """
        for board in self._boards:
            if board.boardpart == boardpart:
                return board
        key = _strip_boardpart_version(boardpart)
        candidates = [b for b in self._boards if b.boardpart and _strip_boardpart_version(b.boardpart) == key]
        return candidates[0] if len(candidates) == 1 else None

    @property
    def boards(self) -> list[BoardEntry]:
        """全ボードエントリのリスト."""
        return list(self._boards)


def _load_or_warn() -> BoardDb | None:
    """:meth:`BoardDb.load`, or ``None`` after a warning when it cannot be loaded."""
    try:
        return BoardDb.load()
    except (OSError, ValueError) as exc:
        # Only what a damaged or unreadable file raises: a programming error (TypeError and such) still surfaces.
        reason = str(exc)
    _log.warning("The Board DB cannot be loaded, so none of its boards are used: %s", reason)
    return None
