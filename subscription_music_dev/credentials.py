"""Load owner-provisioned session files without exposing secrets in logs."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TypeGuard

_JWT_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class Credentials:
    """Keep tokens out of representations and outside the provider source tree."""

    access_token: str = field(repr=False)
    user_agent: str
    has_session: str = field(default="1", repr=False)
    refresh_token: str | None = field(default=None, repr=False)

    def with_rotated_tokens(self, access: object, refresh: object) -> Credentials:
        """Accept only a complete pair of valid token values, without echoing either."""
        if not _is_token(access) or not _is_token(refresh):
            raise ValueError("Invalid rotated Lossless.am session cookies")
        return replace(self, access_token=access, refresh_token=refresh)


def _is_token(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) <= 8192 and _JWT_SHAPE.fullmatch(value) is not None


def _read(path: str) -> dict[str, object]:
    fd = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
            raise ValueError("Invalid session configuration")
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Session files must be owned by the service user and private")
        value = json.load(file)
    if not isinstance(value, dict):
        raise TypeError("Invalid session configuration shape")
    return value


def load_credentials(session_file: str, client_file: str) -> Credentials:
    """Read the seed session and client configuration without changing either file."""
    data = _read(session_file)
    config = _read(client_file)
    access = data.get("jwt_access")
    agent = config.get("user_agent")
    marker = data.get("has_session", "1")
    if not _is_token(access):
        raise ValueError("Missing or invalid access credential")
    refresh: str | None = None
    if "jwt_refresh" in data:
        candidate = data["jwt_refresh"]
        if not _is_token(candidate):
            raise ValueError("Invalid refresh credential")
        refresh = candidate
    if not isinstance(marker, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", marker):
        raise ValueError("Invalid session marker")
    if not isinstance(agent, str) or not 1 <= len(agent) <= 512:
        raise ValueError("Missing HTTP client identity")
    if any(ord(char) < 32 or ord(char) > 126 for char in agent):
        raise ValueError("Invalid HTTP client identity")
    return Credentials(
        access_token=access, user_agent=agent, has_session=marker, refresh_token=refresh
    )
