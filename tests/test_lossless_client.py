"""Offline contract tests for the Lossless.am HTTP client."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import aiohttp
import pytest
from aiohttp import web

FAKE_COOKIE_VALUE = "test-access"
REQUESTS = web.AppKey("requests", list[dict[str, Any]])
DEVICES = web.AppKey("devices", dict[str, dict[str, str | None]])
DEVICE_FAILURE = web.AppKey("device_failure", list[str])
DEVICE_ID = UUID("365623b6-f71d-4ed1-bb60-e4e108986119")
OTHER_DEVICE_ID = UUID("05d4eb14-9f48-4caf-9a05-d1bcb75f3581")
_DEVICE_SETTINGS = {
    "label": "Music Assistant (Lossless.am)",
    "platform": "Music Assistant",
    "stream_codec_wifi": "mqa",
    "stream_codec_cellular": "mqa",
}

_CLIENT_PATH = Path(__file__).parents[1] / "subscription_music_dev" / "client.py"
_SPEC = importlib.util.spec_from_file_location("lossless_client_under_test", _CLIENT_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
_CLIENT_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CLIENT_MODULE)
LosslessClient = _CLIENT_MODULE.LosslessClient
LosslessError = _CLIENT_MODULE.LosslessError
NativeQuality = _CLIENT_MODULE.NativeQuality


async def _record(request: web.Request) -> dict[str, Any]:
    entry = {
        "method": request.method,
        "path": request.path,
        "raw_path": request.rel_url.raw_path,
        "query": dict(request.query),
        "headers": dict(request.headers),
        "body": await request.read(),
    }
    request.app[REQUESTS].append(entry)
    return entry


async def _device(request: web.Request) -> web.Response:
    info = await _record(request)
    app = request.app
    device_id = request.match_info["device_id"]
    failures: list[str] = app[DEVICE_FAILURE]
    failure = next(iter(failures), "")
    if request.method == "PUT":
        put_status = {"rate-limit": 429, "auth": 403}.get(failure)
        if put_status is not None:
            return web.Response(status=put_status, text="private-response-body")
        fields = json.loads(info["body"])
        if failure not in ("readback", "post-put-404"):
            app[DEVICES][device_id] = fields
        if failure == "put-identity":
            device_id = str(OTHER_DEVICE_ID)
        return web.json_response({"device": {**fields, "device_id": device_id}})
    if request.method == "DELETE":
        if failure != "delete-readback":
            app[DEVICES].pop(device_id, None)
        return web.Response(status=200, text="OK")
    if failure == "wrong-id":
        device_id = str(OTHER_DEVICE_ID)
    if failure in ("fresh-404", "post-put-404", "delete-404") and device_id not in app[DEVICES]:
        return web.Response(status=404)
    status = {"get-auth": 401, "get-rate": 429}.get(failure)
    if status is not None:
        return web.Response(status=status, headers={"Retry-After": "60"})
    fields = app[DEVICES].get(device_id, dict.fromkeys(_DEVICE_SETTINGS))
    return web.json_response({"device": {**fields, "device_id": device_id}})


@pytest.fixture
async def service(aiohttp_server: Any) -> Any:  # noqa: C901
    """Start a local HTTP server that records requests without contacting the service."""
    app = web.Application()
    app[REQUESTS] = []
    app[DEVICES] = {}
    app[DEVICE_FAILURE] = []

    async def me(request: web.Request) -> web.Response:
        await _record(request)
        return web.json_response({"user": {"id": 1, "alternative_search": False}})

    async def search(request: web.Request) -> web.Response:
        await _record(request)
        return web.json_response({"tracks": [{"id": "001"}]})

    async def track(request: web.Request) -> web.Response:
        await _record(request)
        return web.json_response({"tracks": [{"id": "001", "source": request.query["source"]}]})

    async def detail(request: web.Request) -> web.Response:
        await _record(request)
        kind, item_id = request.match_info["kind"], request.match_info["item_id"]
        if item_id == "unauthorized":
            return web.Response(status=403, text="sensitive server body")
        if item_id == "cooldown":
            return web.Response(status=429, headers={"Retry-After": "60"})
        payload: dict[str, Any] = {
            kind: {"id": item_id, "source": request.query["source"]},
            "tracks": [],
        }
        if kind == "artist":
            payload["discography"] = {"total": 0, "groups": []}
        return web.json_response(payload)

    async def token(request: web.Request) -> web.Response:
        await _record(request)
        count = sum(r["path"] == "/api/stream/token" for r in app[REQUESTS])
        return web.json_response({"stream_token": f"minted-token-{count}"})

    async def stream(request: web.Request) -> web.Response:
        await _record(request)
        assert request.headers.get("Range") == "bytes=0-63"
        response = web.Response(status=206, body=b"x" * 64)
        device = app[DEVICES].get(request.query["_did"], {})
        is_mp3 = device.get("stream_codec_wifi") == "mp3"
        response.headers["Content-Type"] = "audio/mpeg" if is_mp3 else "audio/mp4"
        response.headers["X-Track-Container"] = "mp3" if is_mp3 else "flac"
        response.headers["X-Track-Bitrate"] = "320" if is_mp3 else "1040"
        response.headers["Set-Cookie"] = "leak=secret"
        return response

    async def forbidden(request: web.Request) -> web.Response:
        await _record(request)
        return web.Response(status=401, text="sensitive server body")

    async def redirect(request: web.Request) -> web.Response:
        await _record(request)
        return web.Response(status=302, headers={"Location": "/api/me"})

    async def limited(request: web.Request) -> web.Response:
        await _record(request)
        return web.Response(status=429, headers={"Retry-After": "0.2"})

    async def malformed(request: web.Request) -> web.Response:
        await _record(request)
        return web.Response(body=b"not-json", content_type="application/json")

    app.add_routes(
        [
            web.get("/api/me", me),
            web.post("/api/search", search),
            web.get("/api/track/{item_id}", track),
            web.get("/api/{kind:album|artist}/{item_id}", detail),
            web.route("*", "/api/devices/{device_id}", _device),
            web.post("/api/stream/token", token),
            web.get("/api/stream/track", stream),
            web.get("/api/forbidden", forbidden),
            web.get("/api/redirect", redirect),
            web.get("/api/limited", limited),
            web.get("/api/malformed", malformed),
        ]
    )
    return await aiohttp_server(app)


@pytest.fixture
async def client(service: Any) -> Any:
    """Create a client against the local fixture server."""
    async with aiohttp.ClientSession() as session:
        # Prove ambient session cookies are not forwarded with the client's auth cookie.
        session.cookie_jar.update_cookies(
            {"ambient": "must-not-leak"}, response_url=service.make_url("/")
        )
        yield LosslessClient(
            session,
            access_token=FAKE_COOKIE_VALUE,
            user_agent="offline-test/1.0",
            base_url=str(service.make_url("/")),
            request_interval=0,
        )


@pytest.mark.asyncio
async def test_validate_uses_explicit_headers_and_accepts_user_object(
    client: Any, service: Any
) -> None:
    """Send the explicit user agent and isolated auth cookies."""
    await client.validate()
    request = service.app[REQUESTS][0]
    assert request["headers"]["User-Agent"] == "offline-test/1.0"
    assert request["headers"]["Accept"] == "application/json"
    assert request["headers"]["Cookie"] == "jwt_access=test-access; has_session=1"
    assert "ambient" not in request["headers"]["Cookie"]


@pytest.mark.asyncio
async def test_search_and_track_metadata_are_cached_and_defensively_copied(
    client: Any, service: Any
) -> None:
    """Avoid repeat metadata requests and isolate cached return values."""
    first = await client.search("Björk")
    first["tracks"].clear()
    assert await client.search("Björk") == {"tracks": [{"id": "001"}]}
    assert await client.get_track("catalog", "001") == {
        "tracks": [{"id": "001", "source": "catalog"}]
    }
    assert await client.get_track("catalog", "001") == {
        "tracks": [{"id": "001", "source": "catalog"}]
    }
    assert len(service.app[REQUESTS]) == 2
    search_req, track_req = service.app[REQUESTS]
    assert search_req["method"] == "POST"
    assert json.loads(search_req["body"])["query"] == "Björk"
    assert track_req["path"] == "/api/track/001"
    assert track_req["query"] == {"source": "catalog"}


@pytest.mark.asyncio
async def test_stream_probe_uses_token_only_in_query_and_does_not_return_cookies(
    client: Any, service: Any
) -> None:
    """Probe exactly one range and keep cookies out of returned headers."""
    url, headers = await client.stream_details("catalog", "001", device_id=DEVICE_ID)
    token_req, stream_req = service.app[REQUESTS]
    assert token_req["method"] == "POST"
    assert token_req["path"] == "/api/stream/token"
    assert token_req["body"] in (b"", b"{}")
    assert token_req["headers"]["Cookie"] == "jwt_access=test-access; has_session=1"
    assert stream_req["method"] == "GET"
    assert stream_req["query"] == {
        "id": "001",
        "source": "catalog",
        "_net": "wifi",
        "_token": "minted-token-1",
        "_did": str(DEVICE_ID),
    }
    assert stream_req["headers"]["Range"] == "bytes=0-63"
    assert stream_req["headers"]["Cache-Control"] == "no-cache, no-store"
    assert stream_req["headers"]["User-Agent"] == "offline-test/1.0"
    assert not stream_req["headers"].get("Cookie")
    assert parse_qs(urlsplit(url).query)["_token"] == ["minted-token-1"]
    assert "X-Track-Container" in headers
    assert "Set-Cookie" not in headers


async def test_device_quality_changes_across_clients_have_fresh_stream_tokens(service: Any) -> None:
    """Use native device preferences on each reload without sharing signed URLs or formats."""
    modes = ("mqa", "mp3", "flac", "mqa")
    for index, value in enumerate(modes, start=1):
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            client = LosslessClient(
                session,
                access_token=FAKE_COOKIE_VALUE,
                user_agent="offline-test/1.0",
                base_url=str(service.make_url("/")),
                request_interval=0,
            )
            await client.validate()
            await client.configure_device(DEVICE_ID, NativeQuality(value))
            url, headers = await client.stream_details("alt2", "0042", device_id=DEVICE_ID)
        assert parse_qs(urlsplit(url).query) == {
            "id": ["0042"],
            "source": ["alt2"],
            "_net": ["wifi"],
            "_did": [str(DEVICE_ID)],
            "_token": [f"minted-token-{index}"],
        }
        assert headers["Content-Type"] == ("audio/mpeg" if value == "mp3" else "audio/mp4")
        assert headers["X-Track-Container"] == ("mp3" if value == "mp3" else "flac")

    path = f"/api/devices/{DEVICE_ID}"
    requests = service.app[REQUESTS]
    assert [(r["method"], r["path"]) for r in requests] == [
        ("GET", "/api/me"),
        ("GET", path),
        ("PUT", path),
        ("GET", path),
        ("POST", "/api/stream/token"),
        ("GET", "/api/stream/track"),
    ] * 4
    assert [json.loads(r["body"]) for r in requests if r["method"] == "PUT"] == [
        {**_DEVICE_SETTINGS, "stream_codec_wifi": mode, "stream_codec_cellular": mode}
        for mode in modes
    ]
    assert all(
        r["headers"]["Cookie"] == "jwt_access=test-access; has_session=1"
        for r in requests
        if r["path"] == path
    )


async def test_owned_device_noop_and_removal_leave_other_devices_unchanged(
    client: Any, service: Any
) -> None:
    """An exact match needs no write; after removal a null default is not an owned record."""
    devices = service.app[DEVICES]
    devices[str(DEVICE_ID)] = _DEVICE_SETTINGS.copy()
    devices[str(OTHER_DEVICE_ID)] = _DEVICE_SETTINGS.copy()
    await client.configure_device(DEVICE_ID, NativeQuality.MAXIMUM)
    await client.remove_device(DEVICE_ID)
    await client.remove_device(DEVICE_ID)
    assert devices == {str(OTHER_DEVICE_ID): _DEVICE_SETTINGS}
    assert [(r["method"], r["path"]) for r in service.app[REQUESTS]] == [
        (method, f"/api/devices/{DEVICE_ID}") for method in ("GET", "GET", "DELETE", "GET", "GET")
    ]


@pytest.mark.parametrize(
    "foreign",
    [
        {"label": "Browser"},
        {"platform": "Browser"},
        {"label": None},
    ],
)
async def test_foreign_device_is_neither_updated_nor_deleted(
    client: Any, service: Any, foreign: dict[str, str | None]
) -> None:
    """A different owner marker or a partial default is not safe to mutate."""
    service.app[DEVICES][str(DEVICE_ID)] = {**_DEVICE_SETTINGS, **foreign}
    with pytest.raises(LosslessError, match="not owned"):
        await client.configure_device(DEVICE_ID, NativeQuality.MP3)
    with pytest.raises(LosslessError, match="not owned"):
        await client.remove_device(DEVICE_ID)
    assert [r["method"] for r in service.app[REQUESTS]] == ["GET", "GET"]


@pytest.mark.parametrize(
    ("failure", "methods", "message"),
    [
        ("wrong-id", ["GET"], "identity"),
        ("put-identity", ["GET", "PUT"], "identity"),
        ("readback", ["GET", "PUT", "GET"], "did not confirm"),
    ],
)
async def test_device_registration_rejects_identity_and_readback_mismatch(
    client: Any, service: Any, failure: str, methods: list[str], message: str
) -> None:
    """Reject incorrect IDs and never trust a PUT response without exact GET verification."""
    service.app[DEVICE_FAILURE].append(failure)
    with pytest.raises(LosslessError, match=message):
        await client.configure_device(DEVICE_ID, NativeQuality.MP3)
    assert [r["method"] for r in service.app[REQUESTS]] == methods


async def test_device_removal_must_be_confirmed(client: Any, service: Any) -> None:
    """A successful DELETE response alone is not confirmation."""
    service.app[DEVICES][str(DEVICE_ID)] = _DEVICE_SETTINGS.copy()
    service.app[DEVICE_FAILURE].append("delete-readback")
    with pytest.raises(LosslessError, match=r"did not confirm.*removal"):
        await client.remove_device(DEVICE_ID)
    assert [r["method"] for r in service.app[REQUESTS]] == ["GET", "DELETE", "GET"]


async def test_device_404_before_put_and_after_delete(client: Any, service: Any) -> None:
    """An exact 404 can mean absent both for new and for deleted devices."""
    service.app[DEVICE_FAILURE].append("fresh-404")
    await client.configure_device(DEVICE_ID, NativeQuality.MP3)
    service.app[DEVICE_FAILURE][:] = ["delete-404"]
    await client.remove_device(DEVICE_ID)
    await client.remove_device(DEVICE_ID)
    assert [r["method"] for r in service.app[REQUESTS]] == [
        "GET",
        "PUT",
        "GET",
        "GET",
        "DELETE",
        "GET",
        "GET",
    ]


async def test_device_404_after_put_does_not_confirm_registration(
    client: Any, service: Any
) -> None:
    """Only a matching readback confirms a successfully acknowledged PUT."""
    service.app[DEVICE_FAILURE].append("post-put-404")
    with pytest.raises(LosslessError, match="did not confirm"):
        await client.configure_device(DEVICE_ID, NativeQuality.MP3)
    assert [r["method"] for r in service.app[REQUESTS]] == ["GET", "PUT", "GET"]


@pytest.mark.parametrize(("failure", "status"), [("get-auth", 401), ("get-rate", 429)])
async def test_device_initial_get_only_treats_404_as_absent(
    client: Any, service: Any, failure: str, status: int
) -> None:
    """Authorization failures and rate limits must not trigger registration."""
    service.app[DEVICE_FAILURE].append(failure)
    with pytest.raises(LosslessError) as caught:
        await client.configure_device(DEVICE_ID, NativeQuality.MP3)
    assert caught.value.status == status
    assert [r["method"] for r in service.app[REQUESTS]] == ["GET"]


@pytest.mark.parametrize(("failure", "status"), [("auth", 403), ("rate-limit", 429)])
async def test_native_device_http_errors_stop_writes_and_keep_shared_cooldown(
    client: Any, service: Any, failure: str, status: int
) -> None:
    """Do not retry failed PUTs or disclose response bodies; respect a 429 without a header."""
    service.app[DEVICE_FAILURE].append(failure)
    with pytest.raises(LosslessError) as caught:
        await client.configure_device(DEVICE_ID, NativeQuality.MP3)
    assert caught.value.status == status
    assert "private-response-body" not in str(caught.value)
    if status == 429:
        assert caught.value.retry_after == 60
        with pytest.raises(LosslessError, match="rate limit active"):
            await client.stream_details("alt2", "0042", device_id=DEVICE_ID)
    assert [r["method"] for r in service.app[REQUESTS]] == ["GET", "PUT"]


@pytest.mark.asyncio
async def test_unauthorized_redirect_and_malformed_json_fail_closed(client: Any) -> None:
    """Reject non-2xx responses and malformed payloads without body leakage."""
    for path, status, message in (
        ("/api/forbidden", 401, "Lossless.am request failed"),
        ("/api/redirect", 302, "Lossless.am request failed"),
        ("/api/malformed", 200, "Invalid JSON response"),
    ):
        with pytest.raises(LosslessError) as caught:
            await client.get_json(path)
        assert caught.value.status == status
        assert str(caught.value) == message
        assert "sensitive server body" not in str(caught.value)


@pytest.mark.asyncio
async def test_rate_limit_applies_shared_cooldown_without_second_request(
    client: Any, service: Any
) -> None:
    """Apply a shared cooldown immediately after a rate-limit response."""
    with pytest.raises(LosslessError) as caught:
        await client.get_json("/api/limited")
    assert caught.value.status == 429
    assert caught.value.retry_after == pytest.approx(0.2, abs=0.05)
    with pytest.raises(LosslessError) as cooling:
        await client.get_json("/api/me")
    assert cooling.value.status == 429
    assert len(service.app[REQUESTS]) == 1


@pytest.mark.asyncio
async def test_header_injection_is_rejected_without_network(service: Any) -> None:
    """Reject CRLF header injection before attempting a request."""
    injected_value = "bad\r\nInjected: yes"
    with pytest.raises(ValueError, match="Invalid header value"):
        async with aiohttp.ClientSession() as session:
            LosslessClient(
                session,
                access_token=injected_value,
                user_agent="test",
                base_url="http://localhost",
            )
    assert service.app[REQUESTS] == []


@pytest.mark.asyncio
async def test_identifier_path_quoting_preserves_leading_zeroes(client: Any, service: Any) -> None:
    """Keep numeric-looking IDs as strings in their URL-quoted path."""
    await client.get_track("src/with space", "0007")
    request = service.app[REQUESTS][0]
    assert request["path"] == "/api/track/0007"
    assert request["query"]["source"] == "src/with space"


@pytest.mark.asyncio
async def test_metadata_cache_evicts_old_entries(client: Any, service: Any) -> None:
    """Keep the metadata cache at its documented 128-entry maximum."""
    for index in range(129):
        await client.search(f"query-{index}")
    assert len(service.app[REQUESTS]) == 129
    await client.search("query-0")
    assert len(service.app[REQUESTS]) == 130


@pytest.mark.parametrize("kind", ["album", "artist"])
async def test_cached_detail_requests_quote_ids_and_keep_sources_separate(
    client: Any, service: Any, kind: str
) -> None:
    """Use the expected endpoint, exact quoted ID and query, and copy shared cache results."""
    detail = getattr(client, f"get_{kind}")
    first, second = await asyncio.gather(detail("src /", "0007/#?"), detail("src /", "0007/#?"))
    assert first[kind] == second[kind] == {"id": "0007/#?", "source": "src /"}
    first[kind]["id"] = "changed"
    assert second[kind]["id"] == "0007/#?"
    assert (await detail("src /", "0007/#?"))[kind]["id"] == "0007/#?"
    assert (await detail("other", "0007/#?"))[kind]["source"] == "other"
    request, other = service.app[REQUESTS]
    assert request["method"] == other["method"] == "GET"
    assert request["raw_path"] == other["raw_path"] == f"/api/{kind}/0007%2F%23%3F"
    assert request["query"] == (
        {"source": "src /", "paged": "1"} if kind == "artist" else {"source": "src /"}
    )
    assert other["query"] == {**request["query"], "source": "other"}


async def test_coalesces_both_search_and_track_requests(client: Any, service: Any) -> None:
    """Coalesce in-flight search and track requests as well as the new detail endpoints."""
    await asyncio.gather(
        *(client.search("same") for _ in range(4)),
        *(client.get_track("src", "001") for _ in range(4)),
    )
    assert [r["path"] for r in service.app[REQUESTS]] == ["/api/search", "/api/track/001"]


async def test_album_and_artist_share_request_pacing(
    client: Any, service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinct metadata endpoints use the same request interval, including concurrently."""
    interval = 0.05
    monkeypatch.setattr(client, "_request_interval", interval)
    before = asyncio.get_running_loop().time()
    await asyncio.gather(client.get_album("src", "0007"), client.get_artist("src", "0007"))
    assert asyncio.get_running_loop().time() - before >= interval
    assert [r["path"] for r in service.app[REQUESTS]] == ["/api/album/0007", "/api/artist/0007"]


async def test_cancelled_caller_does_not_cancel_shared_request(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first caller cancels independently; a second gets the shared response and cache."""
    started, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    expected: dict[str, Any] = {"tracks": []}

    async def respond(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        started.set()
        await release.wait()
        return expected

    async def follower() -> dict[str, Any]:
        joined.set()
        payload: object = await client.search("exact")
        assert isinstance(payload, dict)
        return payload

    fetch = AsyncMock(side_effect=respond)
    monkeypatch.setattr(client, "_request_json", fetch)
    first = asyncio.create_task(client.search("exact"))
    async with asyncio.timeout(10):
        await started.wait()
        second = asyncio.create_task(follower())
        await joined.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == expected
    assert await client.search("exact") == expected
    fetch.assert_awaited_once_with("POST", "/api/search", params=None, json_body={"query": "exact"})


async def test_last_cancellation_stops_inflight_work_and_does_not_poison_cache(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop an abandoned request; the next caller can retry with a fresh request."""
    started, stopped = asyncio.Event(), asyncio.Event()

    async def wait(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        try:
            await asyncio.Future[None]()
        finally:
            stopped.set()

    monkeypatch.setattr(client, "_request_json", AsyncMock(side_effect=wait))
    task = asyncio.create_task(client.get_album("src", "0007"))
    async with asyncio.timeout(10):
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stopped.wait()
    result = {"album": {"id": "0007"}, "tracks": []}
    fetch = AsyncMock(return_value=result)
    monkeypatch.setattr(client, "_request_json", fetch)
    assert await client.get_album("src", "0007") == result
    fetch.assert_awaited_once()


async def test_detail_errors_are_not_cached_and_429_throttles_all_endpoints(
    client: Any, service: Any
) -> None:
    """Coalesce a transient error, retry an auth rejection and share the 429 cooldown."""
    failures = await asyncio.gather(
        *(client.get_album("src", "unauthorized") for _ in range(3)), return_exceptions=True
    )
    assert all(isinstance(e, LosslessError) and e.status == 403 for e in failures)
    assert len(service.app[REQUESTS]) == 1
    with pytest.raises(LosslessError) as forbidden:
        await client.get_album("src", "unauthorized")
    assert forbidden.value.status == 403
    assert "sensitive server body" not in str(forbidden.value)
    await client.get_album("src", "0007")
    with pytest.raises(LosslessError) as limited:
        await client.get_artist("src", "cooldown")
    assert limited.value.status == 429
    assert limited.value.retry_after == 60
    with pytest.raises(LosslessError) as cooling:
        await client.search("other operation")
    assert cooling.value.status == 429
    assert (await client.get_album("src", "0007"))["album"]["id"] == "0007"
    assert [r["path"] for r in service.app[REQUESTS]] == [
        "/api/album/unauthorized",
        "/api/album/unauthorized",
        "/api/album/0007",
        "/api/artist/cooldown",
    ]
