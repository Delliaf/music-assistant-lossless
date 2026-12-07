"""Exercise scoped account searches against a loopback service and a real journal."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from aiohttp import web

from tests.test_lossless_client import DEVICE_ID, LosslessClient, LosslessError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_SPEC = importlib.util.spec_from_file_location(
    "lossless_source_search_under_test",
    Path(__file__).parents[1] / "subscription_music_dev/source_search.py",
)
assert _SPEC is not None
assert _SPEC.loader is not None
_SOURCE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SOURCE)
Mode = _SOURCE.SourceMode
SourceRecoveryError = _SOURCE.SourceRecoveryError
SourceSearchError = _SOURCE.SourceSearchError


class _Service:
    def __init__(self) -> None:
        self.preferences = {1: False, 2: True}
        self.events: list[tuple[int, str, object]] = []
        self.fail = ""
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.state_dir: Path
        self.url: str

    @staticmethod
    def account(request: web.Request) -> int:
        return 2 if request.cookies["jwt_access"] == "fixture-other" else 1

    async def me(self, request: web.Request) -> web.Response:
        account = self.account(request)
        state = self.preferences[account]
        self.events.append((account, "read", state))
        return web.json_response(
            {"user": {"id": account, "alternative_search": state, "unrelated": 3}}
        )

    async def patch(self, request: web.Request) -> web.Response:
        account = self.account(request)
        data = await request.json()
        assert data.keys() == {"alternative_search"}
        value = data["alternative_search"]
        assert isinstance(value, bool)
        assert list(self.state_dir.glob("*.json"))  # durable intent precedes each write
        self.events.append((account, "write", value))
        if self.fail == "restore" and not value:
            return web.Response(status=503, text="fixture-private-body")
        if self.fail != "readback":
            self.preferences[account] = value
        return web.Response(status=204)

    async def search(self, request: web.Request) -> web.Response:
        account = self.account(request)
        data = await request.json()
        assert not request.query
        assert data.keys() == {"query"}
        self.events.append((account, "search", data["query"]))
        source = "alt2" if self.preferences[account] else "main"
        if data["query"] == "blocked":
            self.entered.set()
            await self.release.wait()
        if self.fail == "429":
            return web.Response(status=429, headers={"Retry-After": "60"})
        if self.fail in {"401", "503"}:
            return web.Response(status=int(self.fail), text="fixture-private-body")
        if self.fail == "wrong-source":
            source = "main" if source == "alt2" else "alt2"
        rows = [{"source": source, "id": item_id} for item_id in ("0007", "0007", "7")]
        return web.json_response(dict.fromkeys(("tracks", "albums", "artists"), rows))

    async def discovery(self, request: web.Request) -> web.Response:
        account = self.account(request)
        source = "alt2" if self.preferences[account] else "main"
        self.events.append((account, "discovery", source))
        return web.json_response({"tracks": [{"id": "0007", "source": source}]})

    @asynccontextmanager
    async def connect(self, identity: str = "fixture-account") -> AsyncIterator[Any]:
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            client = LosslessClient(
                session,
                access_token=identity,
                user_agent="fixture",
                base_url=self.url,
                request_interval=0,
            )
            account = await client.validate()
            await client.enable_source_search(
                _SOURCE.SourceSearch(
                    client,
                    self.state_dir,
                    account,
                    DEVICE_ID,
                    validate=lambda _payload: None,
                )
            )
            try:
                yield client
            finally:
                await client.drain()


@pytest.fixture
async def source_service(aiohttp_server: Any, tmp_path: Path) -> AsyncIterator[_Service]:
    """Use a fresh account service and private writable storage for each test."""
    service = _Service()
    service.state_dir = tmp_path / "search-state"
    app = web.Application()
    app.add_routes(
        [
            web.get("/api/me", service.me),
            web.patch("/api/me/settings", service.patch),
            web.post("/api/search", service.search),
            web.get("/api/new", service.discovery),
        ]
    )
    server = await aiohttp_server(app)
    service.url = str(server.make_url("/"))
    try:
        yield service
    finally:
        service.release.set()


@pytest.mark.parametrize("original", [True, False])
async def test_both_interleaves_exact_ids_and_restores(
    source_service: _Service, *, original: bool
) -> None:
    """Both respects each source's relevance order and restores either original Boolean."""
    service = source_service
    service.preferences[1] = original
    async with service.connect() as client:
        results = await client.search("same", Mode.BOTH)
        for kind in ("tracks", "albums", "artists"):
            assert [(r["source"], r["id"]) for r in results[kind]] == [
                ("main", "0007"),
                ("alt2", "0007"),
                ("main", "7"),
                ("alt2", "7"),
            ]
        assert [value for _, event, value in service.events if event == "write"] == [
            not original,
            original,
        ]
        assert service.events[-1] == (1, "read", original)
        assert not list(service.state_dir.glob("*.json"))
        before = service.events.copy()
        assert await client.search("same", Mode.BOTH) == results
        assert service.events == before


async def test_single_modes_have_separate_coalesced_cache(source_service: _Service) -> None:
    """Identical queries in opposite modes do not share data or switch on a cache hit."""
    service = source_service
    async with service.connect() as client:
        main, alt, copy = await asyncio.gather(
            client.search("same", Mode.MAIN),
            client.search("same", Mode.ALT2),
            client.search("same", Mode.ALT2),
        )
        assert {r["source"] for r in main["tracks"]} == {"main"}
        assert {r["source"] for r in alt["tracks"]} == {"alt2"}
        assert copy == alt
        assert sum(event == "search" for _, event, _ in service.events) == 2
        before = service.events.copy()
        assert await client.search("same", Mode.MAIN) == main
        assert await client.search("same", Mode.ALT2) == alt
        assert service.events == before


async def test_same_account_new_token_serializes_while_other_accounts_progress(
    source_service: _Service,
) -> None:
    """No same-account writes interleave even with another token; other accounts proceed."""
    service = source_service
    async with AsyncExitStack() as stack, asyncio.timeout(10):
        first = await stack.enter_async_context(service.connect())
        refreshed = await stack.enter_async_context(service.connect("fixture-refreshed"))
        other = await stack.enter_async_context(service.connect("fixture-other"))
        assert first.source_lock is refreshed.source_lock
        assert first.source_lock is not other.source_lock
        in_flight = asyncio.create_task(first.search("blocked", Mode.ALT2))
        await service.entered.wait()
        waiting = asyncio.create_task(refreshed.search("queued", Mode.MAIN))
        assert await other.search("other", Mode.MAIN)
        assert not waiting.done()
        assert (1, "search", "queued") not in service.events
        service.release.set()
        await asyncio.gather(in_flight, waiting)
    assert service.preferences == {1: False, 2: True}


@pytest.mark.parametrize("failure", ["readback", "wrong-source", "401", "503"])
async def test_rejects_failed_sources_and_restores(source_service: _Service, failure: str) -> None:
    """Never cache a failed search or substitute an empty catalogue."""
    service = source_service
    async with service.connect() as client:
        service.fail = failure
        expected = LosslessError if failure.isdigit() else SourceSearchError
        with pytest.raises(expected) as caught:
            await client.search("same", Mode.ALT2)
        assert "fixture-private-body" not in str(caught.value)
        assert not service.preferences[1]
        assert not list(service.state_dir.glob("*.json"))
        service.fail = ""
        assert await client.search("same", Mode.ALT2)


@pytest.mark.parametrize("failure", ["restore", "429"])
async def test_marker_survives_failure_and_restart_recovers(
    source_service: _Service, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail visibly without retries, then reconcile the exact marker on fresh init."""
    service = source_service
    async with service.connect() as client:
        service.fail = failure
        with pytest.raises(SourceRecoveryError, match="Could not restore"):
            await client.search("request", Mode.ALT2)
        (journal,) = service.state_dir.glob("*.json")
        data = json.loads(journal.read_text(encoding="utf-8"))
        assert data.keys() == {"version", "owner", "account", "original", "attempted"}
        assert data["original"] is False
        assert service.preferences[1]
        if failure == "429":
            before = service.events.copy()
            with pytest.raises(SourceRecoveryError):
                await client.search("another", Mode.ALT2)
            assert service.events == before
            monkeypatch.setattr(client._pacing, "cooldown", 0.0)  # noqa: SLF001 - expire cooldown deterministically
    service.fail = ""
    async with service.connect("fixture-refreshed"):
        assert not journal.exists()
        assert service.preferences == {1: False, 2: True}


@pytest.mark.parametrize("operation", ["last-caller", "drain", "one-waiter"])
async def test_cancellation_and_drain_restore_before_return(
    source_service: _Service, operation: str
) -> None:
    """Draining or losing the last caller waits for restoration, not session shutdown."""
    service = source_service
    async with service.connect() as client, asyncio.timeout(10):
        task = asyncio.create_task(client.search("blocked", Mode.ALT2))
        await service.entered.wait()
        assert service.preferences[1]
        if operation == "one-waiter":
            ready = asyncio.Event()

            async def join() -> None:
                ready.set()
                await client.search("blocked", Mode.ALT2)

            second = asyncio.create_task(join())
            await ready.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert service.preferences[1]
            service.release.set()
            await second
        else:
            if operation == "drain":
                await client.drain()
            else:
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not list(service.state_dir.glob("*.json"))
        assert service.preferences == {1: False, 2: True}
        assert service.events[-1] == (1, "read", False)
        assert sum(event == "search" for _, event, _ in service.events) == 1


async def test_owned_restore_does_not_spend_a_redundant_account_request(
    source_service: _Service,
) -> None:
    """Restore writes and confirms the original flag without a redundant preliminary GET."""
    service = source_service
    async with service.connect() as client:
        service.events.clear()
        await client.search("cold", Mode.BOTH)
        assert [(event, value) for _, event, value in service.events] == [
            ("read", False),
            ("search", "cold"),
            ("write", True),
            ("read", True),
            ("search", "cold"),
            ("write", False),
            ("read", False),
        ]
        assert service.preferences[1] is False
        assert not list(service.state_dir.glob("*.json"))


async def test_discovery_waits_until_a_temporary_source_is_restored(
    source_service: _Service,
) -> None:
    """A simultaneous homepage read must never observe the other search catalogue."""
    service = source_service
    async with service.connect() as client:
        search = asyncio.create_task(client.search("blocked", Mode.ALT2))
        await service.entered.wait()
        discovery = asyncio.create_task(client.get_discovery("new"))
        await asyncio.sleep(0)
        assert service.preferences.get(1) is True
        assert not any(event == "discovery" for _, event, _ in service.events)
        service.release.set()
        await search
        payload = await discovery
        assert payload["tracks"][0]["source"] == "main"
        assert service.preferences[1] is False
        assert service.events[-1] == (1, "discovery", "main")


async def test_discovery_refuses_to_read_with_failed_pending_recovery(
    source_service: _Service,
) -> None:
    """A crash journal is recovered before discovery and a failed restore stops the read."""
    service = source_service
    async with service.connect() as client:
        search = client._source_search  # noqa: SLF001 - exercise real persistent recovery
        assert search is not None
        await search._write(  # noqa: SLF001 - create an actual crash-recovery journal
            _SOURCE._Intent(original=False, attempted=True, owner=search._owner)  # noqa: SLF001
        )
        service.preferences[1] = True
        service.fail = "restore"
        with pytest.raises(SourceRecoveryError):
            await client.get_discovery("new")
        assert not any(event == "discovery" for _, event, _ in service.events)
        service.fail = ""
        result = await client.get_discovery("new")
        assert result["tracks"][0]["source"] == "main"
        assert service.preferences[1] is False
        assert not list(service.state_dir.glob("*.json"))
