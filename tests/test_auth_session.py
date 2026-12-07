"""Exercise durable session rotation with synthetic cookies and loopback HTTP only."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import aiohttp
import pytest
from aiohttp import web

from tests.test_lossless_client import LosslessClient, LosslessError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import ModuleType


def _load_module(name: str) -> ModuleType:
    path = Path(__file__).parents[1] / "subscription_music_dev" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"lossless_test_{name}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_AUTH = _load_module("auth_session")
Credentials = _load_module("credentials").Credentials
AuthSession = _AUTH.AuthSession
_SEED_ACCESS = "seed.access.fixture"
_SEED_REFRESH = "seed.refresh.fixture"
_NEW_ACCESS = "next.access.fixture"
_NEW_REFRESH = "next.refresh.fixture"
_DEVICE = UUID("365623b6-f71d-4ed1-bb60-e4e108986119")


class _Fixture:
    def __init__(self) -> None:
        self.observed: list[tuple[str, dict[str, str]]] = []
        self.refresh_status = 200
        self.api_status = 200
        self.bad_cookies = ""
        self.patch_attempts: list[dict[str, bool]] = []
        self.alternative = True
        self.path: Path
        self.seed: Path
        self.url: str

    async def me(self, request: web.Request) -> web.Response:
        self.observed.append((request.path, dict(request.cookies)))
        if self.api_status != 200:
            return web.Response(status=self.api_status, headers={"Retry-After": "60"})
        if request.cookies.get("jwt_access") != _NEW_ACCESS:
            return web.Response(status=401)
        assert self.files(), "the rotated cookies must already be on disk at retry"
        return web.json_response({"user": {"id": 7, "alternative_search": self.alternative}})

    async def refresh(self, request: web.Request) -> web.Response:
        self.observed.append((request.path, dict(request.cookies)))
        assert await request.json() == {}
        assert dict(request.cookies) == {"jwt_refresh": _SEED_REFRESH}
        if self.refresh_status != 200:
            return web.Response(
                status=self.refresh_status, text=_SEED_REFRESH, headers={"Retry-After": "60"}
            )
        response = web.Response()
        response.set_cookie(
            "jwt_access", _SEED_ACCESS if self.bad_cookies == "unchanged" else _NEW_ACCESS
        )
        if self.bad_cookies != "missing":
            value = "invalid token" if self.bad_cookies == "invalid" else _NEW_REFRESH
            response.set_cookie(
                "jwt_refresh", value, max_age=0 if self.bad_cookies == "deleted" else None
            )
        return response

    async def patch(self, request: web.Request) -> web.Response:
        self.observed.append((request.path, dict(request.cookies)))
        body = await request.json()
        assert body == {"alternative_search": False}
        self.patch_attempts.append(body)
        if request.cookies.get("jwt_access") != _NEW_ACCESS:
            return web.Response(status=401)
        self.alternative = body["alternative_search"]
        return web.Response(status=204)

    async def stream_token(self, request: web.Request) -> web.Response:
        self.observed.append((request.path, dict(request.cookies)))
        return web.json_response({"stream_token": "fixture-signed"})

    async def signed_audio(self, request: web.Request) -> web.Response:
        self.observed.append((request.path, dict(request.cookies)))
        return web.Response(status=401)

    async def open(self, seed: Any = None) -> Any:
        credentials = (
            seed
            if seed is not None
            else Credentials(_SEED_ACCESS, "Fixture client", refresh_token=_SEED_REFRESH)
        )
        return await AuthSession.open(self.path, str(self.seed), credentials)

    @asynccontextmanager
    async def connect(self, auth: Any) -> AsyncIterator[Any]:
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            client = LosslessClient(
                session,
                access_token=_SEED_ACCESS,
                user_agent="Fixture client",
                base_url=self.url,
                request_interval=0,
                auth_session=auth,
            )
            try:
                yield client
            finally:
                await client.drain()

    @property
    def refresh_count(self) -> int:
        return sum(path == "/api/auth/refresh" for path, _ in self.observed)

    def files(self) -> list[Path]:
        return list(self.path.glob("*/*.json"))


@pytest.fixture
async def service(aiohttp_server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Fixture:
    """Use isolated synthetic state; Windows cannot verify server POSIX permissions."""
    if os.name == "nt":
        monkeypatch.setattr(_AUTH, "_check_directory", lambda path: path.mkdir(exist_ok=True))
        monkeypatch.setattr(_AUTH, "_private", lambda _stat, _mask: True)
        monkeypatch.setattr(_AUTH, "_sync_directory", lambda _path: None)
    fixture = _Fixture()
    fixture.path = tmp_path / "storage"
    fixture.path.mkdir()
    fixture.seed = tmp_path / "seed.json"
    fixture.seed.write_text("read-only-fixture", encoding="utf-8")
    app = web.Application()
    app.add_routes(
        [
            web.get("/api/me", fixture.me),
            web.post("/api/auth/refresh", fixture.refresh),
            web.patch("/api/me/settings", fixture.patch),
            web.post("/api/stream/token", fixture.stream_token),
            web.get("/api/stream/track", fixture.signed_audio),
        ]
    )
    server = await aiohttp_server(app)
    fixture.url = str(server.make_url("/"))
    return fixture


async def test_rotation_persists_before_retry_and_is_used_after_restart(service: _Fixture) -> None:
    """Only the refresh request carries the refresh cookie; re-open prefers saved tokens."""
    auth = await service.open()
    async with service.connect(auth) as client:
        assert await client.validate() == 7
    assert service.observed == [
        ("/api/me", {"jwt_access": _SEED_ACCESS, "has_session": "1"}),
        ("/api/auth/refresh", {"jwt_refresh": _SEED_REFRESH}),
        ("/api/me", {"jwt_access": _NEW_ACCESS, "has_session": "1"}),
    ]
    (record,) = service.files()
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data == {
        "version": 1,
        "binding": record.stem,
        "jwt_access": _NEW_ACCESS,
        "jwt_refresh": _NEW_REFRESH,
    }
    if os.name == "posix":
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
        assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700
    assert service.seed.read_text(encoding="utf-8") == "read-only-fixture"
    _AUTH._SESSIONS.clear()  # noqa: SLF001 - simulate a fresh process without touching the file
    restarted = await service.open()
    assert _NEW_ACCESS not in repr(restarted)
    async with service.connect(restarted) as client:
        assert await client.validate() == 7
    assert service.refresh_count == 1
    replacement = Credentials(
        "replacement.access.fixture", "Fixture client", refresh_token=_SEED_REFRESH
    )
    service.seed.write_text("replacement-fixture", encoding="utf-8")
    assert (await service.open(replacement)).access_token == replacement.access_token


async def test_two_clients_share_one_rotation(service: _Fixture) -> None:
    """Separate clients using the same seed converge on the first successful rotation."""
    first, second = await asyncio.gather(service.open(), service.open())
    async with service.connect(first) as one, service.connect(second) as two:
        first_account, second_account = await asyncio.gather(one.validate(), two.validate())
        assert first_account == 7
        assert second_account == 7
    assert service.refresh_count == 1
    assert first.access_token == second.access_token == _NEW_ACCESS


async def test_repeated_access_cookie_does_not_repeat_the_exchange(service: _Fixture) -> None:
    """Keep the rotated refresh cookie without repeatedly exchanging rejected access."""
    service.bad_cookies = "unchanged"
    first, second = await asyncio.gather(service.open(), service.open())
    async with service.connect(first) as one, service.connect(second) as two:
        results = await asyncio.gather(one.validate(), two.validate(), return_exceptions=True)
    assert all(isinstance(result, LosslessError) for result in results)
    assert service.refresh_count == 1
    (record,) = service.files()
    assert json.loads(record.read_text(encoding="utf-8"))["jwt_refresh"] == _NEW_REFRESH


async def test_absent_refresh_keeps_original_401(service: _Fixture) -> None:
    """An access-only configuration does not attempt refresh or create credential files."""
    auth = await service.open(Credentials(_SEED_ACCESS, "Fixture client"))
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError) as failure:
            await client.validate()
    assert failure.value.status == 401
    assert service.refresh_count == 0
    assert not service.files()


@pytest.mark.parametrize("mode", ["missing", "invalid", "deleted"])
async def test_bad_refresh_cookies_are_redacted_and_not_saved(service: _Fixture, mode: str) -> None:
    """Reject partial, malformed and explicitly deleted cookies without retry storms."""
    service.bad_cookies = mode
    auth = await service.open()
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError, match="Could not verify or store") as failure:
            await client.validate()
        await _assert_refresh_cooldown(client)
    assert _NEW_ACCESS not in str(failure.value)
    assert _SEED_REFRESH not in str(failure.value)
    assert not service.files()
    assert service.refresh_count == 1


async def _assert_refresh_cooldown(client: Any) -> None:
    with pytest.raises(LosslessError, match=r"cooling down|rate limit active"):
        await client.validate()


@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_failed_refresh_status_and_cooldown(service: _Fixture, status: int) -> None:
    """Keep the real refresh status and do not replay errors or disclose their bodies."""
    service.refresh_status = status
    auth = await service.open()
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError) as failure:
            await client.validate()
        await _assert_refresh_cooldown(client)
    assert failure.value.status == status
    assert _SEED_REFRESH not in str(failure.value)
    assert service.refresh_count == 1
    assert not service.files()


@pytest.mark.parametrize("status", [403, 451, 429])
async def test_other_metadata_statuses_do_not_refresh(service: _Fixture, status: int) -> None:
    """Only a metadata 401 enables one refresh attempt."""
    service.api_status = status
    auth = await service.open()
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError) as failure:
            await client.validate()
    assert failure.value.status == status
    assert service.refresh_count == 0


async def test_401_after_retry_does_not_refresh_again(service: _Fixture) -> None:
    """A persistently rejected access token stops after one retry and enters cooldown."""
    service.api_status = 401
    auth = await service.open()
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError) as failure:
            await client.validate()
        assert len(service.observed) == 3
        await _assert_refresh_cooldown(client)
    assert failure.value.status == 401
    assert service.refresh_count == 1


async def test_signed_401_does_not_send_cookies_or_refresh(service: _Fixture) -> None:
    """The signed audio probe stays cookieless; the token endpoint gets access only."""
    auth = await service.open()
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError) as failure:
            await client.stream_details("alt2", "0042", device_id=_DEVICE)
    assert failure.value.status == 401
    assert service.observed == [
        ("/api/stream/token", {"jwt_access": _SEED_ACCESS, "has_session": "1"}),
        ("/api/stream/track", {}),
    ]


async def test_refresh_retries_exact_source_restoration(service: _Fixture) -> None:
    """A 401 during the restoration PATCH preserves its narrow payload and readback."""
    auth = await service.open()
    async with service.connect(auth) as client:
        await client.write_search_preference(alternative=False)
        assert not await client.read_search_preference(7)
        with pytest.raises(LosslessError, match="account identity changed"):
            await client.read_search_preference(9)
    assert service.patch_attempts == [{"alternative_search": False}] * 2
    assert service.refresh_count == 1


async def test_failed_write_retains_rotation_without_reusing_spent_refresh(
    service: _Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No retry until durable save; later save the staged cookies without another refresh."""
    auth = await service.open()
    save = _AUTH._save  # noqa: SLF001 - exercise the write-failure boundary

    def fail(_path: Path, _credentials: object) -> None:
        raise OSError(_NEW_REFRESH)

    monkeypatch.setattr(_AUTH, "_save", fail)
    async with service.connect(auth) as client:
        with pytest.raises(LosslessError, match="Could not verify or store") as failure:
            await client.validate()
        assert _NEW_REFRESH not in str(failure.value)
        assert auth.access_token == _SEED_ACCESS
        assert len(service.observed) == 2
        assert not service.files()
        monkeypatch.setattr(_AUTH, "_save", save)
        monkeypatch.setattr(auth._state, "retry_at", 0.0)  # noqa: SLF001 - expire cooldown deterministically
        assert await client.validate() == 7
    assert service.refresh_count == 1
    assert service.files()


async def test_cancellation_and_drain_wait_for_durable_rotation(
    service: _Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unloading must not close HTTP or discard cookies received before cancellation."""
    auth = await service.open()
    save = _AUTH._save  # noqa: SLF001 - hold the persistence step after receiving cookies
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def held(path: Path, credentials: object) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        save(path, credentials)

    monkeypatch.setattr(_AUTH, "_save", held)
    async with service.connect(auth) as client, asyncio.timeout(10):
        lookup = asyncio.create_task(client.validate())
        await entered.wait()
        lookup.cancel()
        drain = asyncio.create_task(client.drain())
        try:
            await asyncio.sleep(0)
            assert not drain.done()
            assert not lookup.done()
            assert not service.files()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await lookup
        await drain
    assert len(service.observed) == 2  # no retry for a cancelled caller
    assert auth.access_token == _NEW_ACCESS
    assert service.files()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions and symlinks are server-only")
@pytest.mark.parametrize("kind", ["directory", "symlink", "mode", "binding"])
async def test_persistence_rejects_untrusted_cache(service: _Fixture, kind: str) -> None:
    """Untrusted filesystem state is never loaded and is not reset to an expired seed."""
    auth = await service.open()
    async with service.connect(auth) as client:
        assert await client.validate() == 7
    (record,) = service.files()
    _AUTH._SESSIONS.clear()  # noqa: SLF001 - force a fresh disk read
    if kind == "directory":
        record.parent.chmod(0o755)
    elif kind == "mode":
        record.chmod(0o644)
    elif kind == "binding":
        record.write_text(
            json.dumps(
                {
                    "version": 1,
                    "binding": "other",
                    "jwt_access": _NEW_ACCESS,
                    "jwt_refresh": _NEW_REFRESH,
                }
            ),
            encoding="utf-8",
        )
    else:
        record.unlink()
        record.symlink_to(service.seed)
    with pytest.raises(ValueError, match="Could not open private") as failure:
        await service.open()
    assert _NEW_REFRESH not in str(failure.value)
