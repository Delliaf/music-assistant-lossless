"""Persist rotated Lossless.am session cookies separately from the read-only seed."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .credentials import Credentials

_BACKOFF = 30.0
_MAX_BYTES = 32768
_SUBDIR = "subscription_music_dev-auth"


class _SessionState:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.current: Credentials | None = None
        self.pending: Credentials | None = None
        self.retry_at = 0.0


_SESSIONS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, Path], _SessionState] = (
    WeakValueDictionary()
)


class AuthSession:
    """Share a durable token pair and one refresh lock per seed in this event loop."""

    def __init__(self, path: Path, state: _SessionState) -> None:
        """Use the token state initialized by :meth:`open`."""
        self._path = path
        self._state = state

    @classmethod
    async def open(
        cls, storage_path: Path, session_file: str, credentials: Credentials
    ) -> AuthSession:
        """
        Open the private store for this exact seed revision without modifying the seed.

        :param storage_path: Existing writable Music Assistant storage directory.
        :param session_file: Path to the already loaded seed file.
        :param credentials: Validated seed credentials.
        """
        return await cls._open(
            lambda: _cache_path(storage_path, session_file, credentials), credentials
        )

    @classmethod
    async def open_imported(
        cls, storage_path: Path, credentials: Credentials, *, server_id: str, instance_id: str
    ) -> AuthSession:
        """
        Open the rotation cache for one encrypted setup seed without a plaintext seed file.

        :param storage_path: Existing writable Music Assistant storage directory.
        :param credentials: Validated credentials from encrypted provider setup data.
        :param server_id: Stable Music Assistant server identity.
        :param instance_id: Stable provider instance identity on that server.
        """
        return await cls._open(
            lambda: _imported_cache_path(storage_path, server_id, instance_id, credentials),
            credentials,
        )

    @classmethod
    async def _open(cls, get_path: Callable[[], Path], credentials: Credentials) -> AuthSession:
        try:
            path = await asyncio.to_thread(get_path)
            key = (asyncio.get_running_loop(), path)
            state = _SESSIONS.get(key)
            if state is None:
                state = _SESSIONS[key] = _SessionState()
            async with state.lock:
                if state.current is None:
                    state.current = (
                        credentials
                        if credentials.refresh_token is None
                        else await asyncio.to_thread(_load, path, credentials)
                    )
        except OSError, ValueError, RecursionError:
            raise ValueError("Could not open private Lossless.am session storage") from None
        return cls(path, state)

    @property
    def access_token(self) -> str:
        """Return the access cookie value; ordinary requests never need the refresh cookie."""
        return self._current.access_token

    @property
    def can_refresh(self) -> bool:
        """Report whether a refresh credential was provisioned."""
        return self._current.refresh_token is not None

    @property
    def _current(self) -> Credentials:
        current = self._state.current
        assert current is not None
        return current

    def defer_refresh(self, delay: float, *, access: str | None = None) -> None:
        """Apply a shared cooldown, optionally only while the rejected access token is current."""
        if access is None or access == self.access_token:
            self._state.retry_at = max(self._state.retry_at, time.monotonic() + delay)

    async def refresh_after(
        self, rejected_access: str, exchange: Callable[[str], Awaitable[tuple[str, str]]]
    ) -> float:
        """
        Refresh once for the rejected access value; return a remaining cooldown or zero.

        The HTTP client shields this complete operation, including the durable write.
        A valid rotation that failed to persist is saved on a later attempt rather
        than submitting the now-spent refresh cookie again.
        """
        state = self._state
        async with state.lock:
            current = self._current
            if current.access_token != rejected_access:
                return 0
            remaining = state.retry_at - time.monotonic()
            if remaining > 0:
                return remaining
            refresh_cookie = current.refresh_token
            if refresh_cookie is None:
                raise ValueError("No Lossless.am refresh credential was configured")
            try:
                if state.pending is None:
                    access, refresh = await exchange(refresh_cookie)
                    state.pending = current.with_rotated_tokens(access, refresh)
                rotated = state.pending
                await asyncio.to_thread(_save, self._path, rotated)
            except OSError:
                self.defer_refresh(_BACKOFF)
                raise ValueError("Could not save rotated Lossless.am session") from None
            except Exception:
                self.defer_refresh(_BACKOFF)
                raise
            state.current = rotated
            state.pending = None
            state.retry_at = 0.0
            if rotated.access_token == rejected_access:
                # Persist the new pair, but do not spin if the service repeated the rejected access value.
                self.defer_refresh(_BACKOFF)
            return 0


def _cache_path(storage: Path, session_file: str, seed: Credentials) -> Path:
    directory = _auth_directory(storage)
    canonical_seed = Path(session_file).resolve(strict=True)
    if directory == canonical_seed.parent:
        raise ValueError("Invalid Lossless.am session storage location")
    return _bound_path(directory, (str(canonical_seed),), seed)


def _imported_cache_path(
    storage: Path, server_id: str, instance_id: str, seed: Credentials
) -> Path:
    if not server_id.strip() or not instance_id.strip():
        raise ValueError("Missing stable Music Assistant identity for imported session")
    return _bound_path(
        _auth_directory(storage), ("encrypted-setup-v1", server_id, instance_id), seed
    )


def _auth_directory(storage: Path) -> Path:
    directory = storage.resolve(strict=True) / _SUBDIR
    if directory.is_relative_to(Path(__file__).resolve().parent):
        raise ValueError("Invalid Lossless.am session storage location")
    return directory


def _bound_path(directory: Path, identity: tuple[str, ...], seed: Credentials) -> Path:
    serialized = json.dumps([*identity, seed.access_token, seed.refresh_token, seed.has_session])
    binding = hashlib.sha256(serialized.encode()).hexdigest()
    return directory / f"{binding}.json"


def _private(info: os.stat_result, mask: int) -> bool:
    # The server runs on POSIX; do not silently treat an unknown Windows ACL as private.
    return (
        os.name == "posix"
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) & mask == 0
    )


def _check_directory(directory: Path) -> None:
    if os.name != "posix":
        raise ValueError("Cannot verify private Lossless.am session storage on this platform")
    created = False
    try:
        directory.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        pass
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or not _private(info, 0o077):
        raise ValueError("Lossless.am token directory is not private")
    if created:
        _sync_directory(directory.parent)


def _check_file(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _private(info, 0o177):
        raise ValueError("Lossless.am token file is not private")


def _load(path: Path, seed: Credentials) -> Credentials:
    _check_directory(path.parent)
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("Invalid Lossless.am token file type")
        fd = os.open(path, flags)
    except FileNotFoundError:
        return seed
    with os.fdopen(fd, "rb") as file:
        _check_file(os.fstat(file.fileno()))
        raw = file.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("Invalid Lossless.am token file size")
    data: object = json.loads(raw)
    if (
        not isinstance(data, dict)
        or data.keys() != {"version", "binding", "jwt_access", "jwt_refresh"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["binding"] != path.stem
    ):
        raise ValueError("Invalid Lossless.am token file")
    return seed.with_rotated_tokens(data["jwt_access"], data["jwt_refresh"])


def _save(path: Path, credentials: Credentials) -> None:
    _check_directory(path.parent)
    with suppress(FileNotFoundError):
        _check_file(path.lstat())
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".session-")
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(
                {
                    "version": 1,
                    "binding": path.stem,
                    "jwt_access": credentials.access_token,
                    "jwt_refresh": credentials.refresh_token,
                },
                file,
            )
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
