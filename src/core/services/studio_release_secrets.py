"""Read Studio credentials from one explicit, private source."""

import os
import re
import stat
from pathlib import Path


def private_file(path: Path, limit: int) -> bytes:
    if not path.is_absolute():
        raise ValueError("Invalid Studio secret file")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}):
            raise ValueError("Invalid Studio secret file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Invalid Studio secret file")
    return raw


def _read(name: str, pattern: str, limit: int) -> str:
    value, filename = os.getenv(name), os.getenv(name + "_FILE")
    if (value is None) == (filename is None):
        raise ValueError("Studio secret requires exactly one source")
    if filename is not None:
        try:
            value = private_file(Path(filename), limit + 1).removesuffix(b"\n").decode("ascii")
        except (ValueError, OSError):
            raise ValueError("Invalid Studio secret file") from None
    if value is None or not re.fullmatch(pattern, value):
        raise ValueError("Invalid Studio secret value")
    return value


def bearer(name: str) -> str:
    return _read(name, r"[A-Za-z0-9._~-]{32,512}", 512)


def owner_key(name: str) -> str:
    return _read(name, r"[0-9a-f]{64}", 64)
