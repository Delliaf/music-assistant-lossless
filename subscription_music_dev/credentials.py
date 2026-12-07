"""Validate owner-provisioned session bundles without exposing their contents."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TypeGuard

_JWT_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_MAX_IMPORT_BYTES = 20 * 1024
_BUNDLE_KEYS = {"jwt_access", "jwt_refresh", "has_session", "user_agent"}


@dataclass(frozen=True, slots=True)
class Credentials:
    """Keep tokens out of representations and outside the provider source tree."""

    access_token: str = field(repr=False)
    user_agent: str = field(repr=False)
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
    """Read the legacy seed and client configuration without changing either file."""
    return _validate(_read(session_file), _read(client_file).get("user_agent"))


def parse_session_bundle(raw: object, user_agent: object = None) -> Credentials:
    """
    Validate a bounded, flat JSON object entered in the encrypted setup flow.

    :param raw: Minimal session JSON; not an HAR file or browser profile export.
    :param user_agent: Optional User-Agent override.
    """
    if not isinstance(raw, str) or len(raw) > _MAX_IMPORT_BYTES:
        raise ValueError("Invalid session JSON size or type")
    try:
        size = len(raw.encode("utf-8"))
    except UnicodeError:
        raise ValueError("Invalid session JSON encoding") from None
    if size > _MAX_IMPORT_BYTES:
        raise ValueError("Session JSON exceeds the size limit")
    _check_flat_object(raw)
    try:
        data: object = json.loads(raw, object_pairs_hook=_unique_entries)
    except json.JSONDecodeError, RecursionError:
        raise ValueError("Invalid session JSON") from None
    if not isinstance(data, dict) or data.keys() - _BUNDLE_KEYS:
        raise ValueError("Use only the supported fields in a minimal session JSON object")

    agent = _validate_agent(data["user_agent"]) if "user_agent" in data else None
    if user_agent is not None and not (isinstance(user_agent, str) and not user_agent.strip(" ")):
        agent = _validate_agent(user_agent)
    return _validate(data, agent)


def _check_flat_object(raw: str) -> None:
    text = raw.lstrip()
    if not text.startswith("{"):
        raise ValueError("Session JSON must be a flat object")
    in_string = escaped = False
    for char in text[1:]:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            raise ValueError("Session JSON must not contain nested data")


def _unique_entries(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Session JSON contains duplicate fields")
    return data


def _validate(data: dict[str, object], agent: object) -> Credentials:
    access = data.get("jwt_access")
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
    return Credentials(
        access_token=access,
        user_agent=_validate_agent(agent),
        has_session=marker,
        refresh_token=refresh,
    )


def _validate_agent(agent: object) -> str:
    if not isinstance(agent, str) or len(agent) > 512 or not agent.strip():
        raise ValueError("Missing or invalid User-Agent")
    if any(ord(char) < 32 or ord(char) > 126 for char in agent):
        raise ValueError("Invalid User-Agent")
    return agent
