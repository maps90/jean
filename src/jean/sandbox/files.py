"""File access by jean, which is not sandboxed, on paths the agent controls.

The agent cannot open a credential itself, so the remaining route is to have jean do
it: ask for it to be uploaded, or leave a symlink where jean is about to read or write.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path


class OutsideError(PermissionError):
    """The path leads somewhere the agent does not own."""


def _resolve(path: Path, roots: Iterable[Path]) -> Path:
    real = Path(os.path.realpath(path))
    if not any(real.is_relative_to(os.path.realpath(root)) for root in roots):
        raise OutsideError(f"{path} is outside the agent's own directories")
    return real


def _verify_open(fd: int, expected: Path) -> None:
    """The path was checked and then opened; make sure it was not swapped in between."""
    link = f"/proc/self/fd/{fd}"
    if os.path.exists(link) and os.readlink(link) != str(expected):
        raise OutsideError(f"{expected} changed while it was being opened")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise OutsideError(f"{expected} is not a regular file")


def read_within(path: Path, roots: Iterable[Path]) -> bytes:
    real = _resolve(path, roots)
    # NONBLOCK so a fifo left at this path cannot hang jean.
    fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        _verify_open(fd, real)
        return f.read()


def write_within(path: Path, data: bytes, roots: Iterable[Path]) -> None:
    roots = list(roots)
    _resolve(path, roots)  # before mkdir, which would follow a planted symlink
    path.parent.mkdir(parents=True, exist_ok=True)
    real = _resolve(path, roots)
    # No O_TRUNC: nothing may be destroyed until the open file is known to be ours.
    fd = os.open(real, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb") as f:
        _verify_open(fd, real)
        f.truncate(0)
        f.write(data)
