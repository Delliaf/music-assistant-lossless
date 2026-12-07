"""Apply and recover an authorized, temporary Lossless.am search preference."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import tempfile
from collections.abc import Awaitable, Callable, Coroutine
from enum import StrEnum
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID, uuid5

if TYPE_CHECKING:
    from .client import LosslessClient

_LOGGER = logging.getLogger(__name__)
_NAMESPACE = UUID("956543ba-574a-489d-a98d-6901141512dd")
_TYPES = ("tracks", "albums", "artists")


class SourceMode(StrEnum):
    """The two verified catalogues and their combined search mode."""

    BOTH = "both"
    MAIN = "main"
    ALT2 = "alt2"


class SourceSearchError(Exception):
    """A safe error validating a search source or its recovery state."""


class SourceRecoveryError(SourceSearchError):
    """The saved preference could not be confirmed as restored."""

    def __init__(self, cause: Exception) -> None:
        """Retain structured failure metadata without putting it in the error message."""
        super().__init__("Could not restore the Lossless.am account search preference")
        self.cause = cause


class _Intent(NamedTuple):
    original: bool
    attempted: bool
    owner: str


class SourceSearch:
    """
    Serialize this account's search transactions within the MA process.

    :param client: The authenticated, paced HTTP client.
    :param state_dir: Shared private state directory in MA storage.
    :param account_id: Validated numeric account identity, never sent to logs.
    :param device_id: Opaque provider instance identity.
    :param validate: Validate catalogue metadata before a response can enter the search cache.
    """

    def __init__(
        self,
        client: LosslessClient,
        state_dir: Path,
        account_id: int,
        device_id: UUID,
        *,
        validate: Callable[[object], None],
    ) -> None:
        """Use one journal per account in this MA storage, recording its initiating instance."""
        self._client = client
        self._account_id = account_id
        self._binding = str(uuid5(_NAMESPACE, str(account_id)))
        self._owner = str(device_id)
        self._path = state_dir / f"{self._binding}.json"
        self._validate = validate

    async def recover(self) -> None:
        """Reconcile recovery intent before this account begins new work."""
        async with self._client.source_lock:
            await _settle(self._recover())

    async def read_current[T](self, read: Callable[[], Awaitable[T]]) -> T:
        """Read account-dependent discovery only after recovery and outside temporary searches."""
        async with self._client.source_lock:
            await _settle(self._recover())
            return await read()

    async def search(self, query: str, mode: SourceMode) -> dict[str, Any]:
        """Fetch each selected catalogue at most once and return only after restoration."""
        async with self._client.source_lock:
            await _settle(self._recover())
            original = await self._read()
            current = SourceMode.ALT2 if original else SourceMode.MAIN
            other = SourceMode.MAIN if original else SourceMode.ALT2
            order = (current, other) if mode == SourceMode.BOTH else (mode,)
            results: dict[SourceMode, dict[str, list[dict[str, Any]]]] = {}
            switched = False
            cancelled = False
            try:
                for source in order:
                    if source != current:
                        switched = True
                        intended = source == SourceMode.ALT2
                        await _settle(self._write(_Intent(original, intended, self._owner)))
                        await _settle(self._select(value=intended))
                    results[source] = _source_rows(await self._client.search_current(query), source)
                    self._validate(results[source])
                if not switched and await self._read() != original:
                    raise SourceSearchError("Lossless.am search preference changed during search")
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                if switched:
                    try:
                        await _settle(self._recover(restore_owned=True))
                    except SourceRecoveryError:
                        if not cancelled:
                            raise
                        _LOGGER.warning("Lossless.am search preference recovery is still pending")
            if mode != SourceMode.BOTH:
                return dict(results[mode])
            return {
                kind: [
                    row
                    for pair in zip_longest(
                        results[SourceMode.MAIN][kind], results[SourceMode.ALT2][kind]
                    )
                    for row in pair
                    if row is not None
                ]
                for kind in _TYPES
            }

    async def _read(self) -> bool:
        return await self._client.read_search_preference(self._account_id)

    async def _select(self, *, value: bool) -> None:
        await self._client.write_search_preference(alternative=value)
        if await self._read() != value:
            raise SourceSearchError("Lossless.am did not confirm the search preference")

    async def _recover(self, *, restore_owned: bool = False) -> None:
        try:
            intent = await asyncio.to_thread(self._load)
            if intent is None:
                return
            if restore_owned or await self._read() != intent.original:
                await self._write(intent._replace(attempted=intent.original))
                await self._select(value=intent.original)
            await asyncio.to_thread(self._clear)
        except Exception as error:  # noqa: BLE001 - all journal and transport failures need safe reporting
            raise SourceRecoveryError(error) from None

    async def _write(self, intent: _Intent) -> None:
        try:
            await asyncio.to_thread(self._save, intent)
        except OSError:
            raise SourceSearchError("Could not save Lossless.am search recovery intent") from None

    def _checked_dir(self) -> None:
        directory = self._path.parent
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            _sync_dir(directory.parent)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or not _private(info, 0o077):
            raise SourceSearchError("Lossless.am search recovery directory is not private")

    def _load(self) -> _Intent | None:
        self._checked_dir()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self._path, flags)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or not _private(info, 0o177):
                raise SourceSearchError("Lossless.am search recovery file is not private")
            raw = file.read(4097)
        if len(raw) > 4096:
            raise SourceSearchError("Invalid Lossless.am search recovery record")
        data: object = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "account", "owner", "original", "attempted"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or data["account"] != self._binding
            or not isinstance(data["owner"], str)
            or str(UUID(data["owner"])) != data["owner"]
            or not isinstance(data["original"], bool)
            or not isinstance(data["attempted"], bool)
        ):
            raise SourceSearchError("Invalid Lossless.am search recovery record")
        return _Intent(data["original"], data["attempted"], data["owner"])

    def _save(self, intent: _Intent) -> None:
        self._checked_dir()
        fd, path = tempfile.mkstemp(dir=self._path.parent, prefix=".pending-")
        temporary = Path(path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(
                    {
                        "version": 1,
                        "account": self._binding,
                        "owner": intent.owner,
                        "original": intent.original,
                        "attempted": intent.attempted,
                    },
                    file,
                )
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self._path)
            _sync_dir(self._path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    def _clear(self) -> None:
        self._path.unlink()
        _sync_dir(self._path.parent)


def _private(info: os.stat_result, mask: int) -> bool:
    if os.name == "nt":
        return True  # Offline Windows tests use the inherited storage ACL.
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) & mask == 0


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


async def _settle[T](operation: Coroutine[Any, Any, T]) -> T:
    """Keep the lock and HTTP session alive while a shielded recovery or write settles."""
    task = asyncio.create_task(operation)
    finished = asyncio.create_task(asyncio.wait((task,)))
    cancelled = False
    while not finished.done():
        try:
            await asyncio.shield(finished)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("Lossless.am search recovery operation failed during cancellation")
        raise asyncio.CancelledError
    return task.result()


def _source_rows(payload: dict[str, Any], source: SourceMode) -> dict[str, list[dict[str, Any]]]:
    if payload.get("error"):
        raise SourceSearchError("Invalid Lossless.am search response")
    results: dict[str, list[dict[str, Any]]] = {}
    for kind in _TYPES:
        rows = payload.get(kind)
        if not isinstance(rows, list):
            raise SourceSearchError("Invalid Lossless.am search response")
        unique: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("source") != source.value:
                raise SourceSearchError("Lossless.am search returned an unexpected source")
            item_id = row.get("id")
            if (
                not isinstance(item_id, (str, int))
                or isinstance(item_id, bool)
                or not str(item_id).strip()
            ):
                raise SourceSearchError("Invalid Lossless.am search identity")
            unique.setdefault(str(item_id), row)
        results[kind] = list(unique.values())
    return results
