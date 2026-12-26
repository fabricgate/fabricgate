"""Writing a file through a temporary one next to it."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

CHUNK_BYTES = 1024 * 1024
"""How much of a file is held in memory while it is copied or hashed."""


def temp_path(directory: Path) -> Path:
    """An unused name in *directory*, one per call, so that concurrent writers never share a file.

    Not mkstemp, which ignores the umask (0600): a pulled file or a cache shared through group permissions
    would become unreadable. The name does not contain the final one, which may already be as long as allowed.
    """
    return directory / f".fabricgate-{uuid.uuid4().hex}.tmp"


@contextlib.contextmanager
def replacing(dest: Path) -> Iterator[BinaryIO]:
    """Open a temporary file in *dest*'s directory that replaces *dest* once the block ends without an error.

    On any exception the temporary file is removed and *dest* stays as it was.
    """
    tmp = temp_path(dest.parent)
    try:
        with open(tmp, "xb") as f:
            yield f
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
