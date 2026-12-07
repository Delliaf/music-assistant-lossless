"""Exercise native discovery descriptors and real paced metadata requests offline."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable

from subscription_music_dev.client import LosslessClient
from subscription_music_dev.provider import decode_key
from tests.test_library_integration import collection
from tests.test_lossless_provider import provider as make_provider
from tests.test_lossless_provider import row

# ruff: noqa: SLF001 - exercise the real adapter with an explicit synthetic client

_FIXTURE_ACCESS = "fixture-access"


def provider() -> Any:
    """Use a complete minimal MA capability fixture, including its backing field."""
    value = make_provider()
    value._supported_features = {ProviderFeature.RECOMMENDATIONS}
    return value


def snapshot() -> dict[str, Any]:
    """Use the independently observed envelope with synthetic public metadata."""
    return {
        "playlist": {"id": "0009", "source": "main", "title": "Fixture discovery"},
        "tracks": [row(), {**row(), "id": "42"}, row()],
    }


async def test_descriptors_are_fast_static_and_do_not_fetch_the_service() -> None:
    """MA descriptors must not wait for live backend calls or import any collection."""
    p = provider()
    p._client.get_discovery = AsyncMock()
    p._client.get_library = AsyncMock()
    folders = await p.get_recommendations()
    assert [x.item_id for x in folders] == ["new", "popular", "playlists"]
    assert all(not x.items and x.provider == p.instance_id for x in folders)
    assert [x.is_playable for x in folders] == [True, True, False]
    assert all(x.path == f"{p.instance_id}://recommendations/{x.item_id}" for x in folders)
    p._client.get_discovery.assert_not_awaited()
    p._client.get_library.assert_not_awaited()
    p._client.search.assert_not_awaited()


@pytest.mark.parametrize("section", ["new", "popular"])
async def test_discovery_uses_exact_metadata_without_per_track_requests(section: str) -> None:
    """Keep backend order and literal IDs, deduplicating only the exact same copy."""
    p = provider()
    p._client.get_discovery = AsyncMock(return_value=snapshot())
    tracks = await p.get_recommendation_items(section)
    assert [decode_key(x.item_id).item_id for x in tracks] == ["0042", "42"]
    assert all(x.media_type == MediaType.TRACK for x in tracks)
    assert all(decode_key(x.item_id).source == "main" for x in tracks)
    p._client.get_discovery.assert_awaited_once_with(section)
    p._client.get_track.assert_not_awaited()
    p._client.search.assert_not_awaited()
    assert "_token=" not in str([x.to_dict() for x in tracks])


@pytest.mark.parametrize(
    "payload",
    [
        {"error": "fixture-private-error", **snapshot()},
        {"tracks": []},
        {"playlist": snapshot()["playlist"]},
        {**snapshot(), "tracks": [row("alt2")]},
        {**snapshot(), "tracks": [{}]},
    ],
)
async def test_discovery_failure_is_not_an_empty_success(payload: dict[str, Any]) -> None:
    """Malformed and source-mismatched advertised sections must fail without private details."""
    p = provider()
    p._client.get_discovery = AsyncMock(return_value=payload)
    with pytest.raises(ResourceTemporarilyUnavailable) as caught:
        await p.get_recommendation_items("new")
    assert "fixture-private-error" not in str(caught.value)


async def test_empty_valid_discovery_and_unknown_section_are_distinct() -> None:
    """An actually empty section is valid; unknown future protocols are not invented."""
    p = provider()
    p._client.get_discovery = AsyncMock(return_value={**snapshot(), "tracks": []})
    assert not await p.get_recommendation_items("new")
    with pytest.raises(MediaNotFoundError):
        await p.get_recommendation_items("arbitrary-future-route")
    assert p._client.get_discovery.await_count == 1


async def test_saved_playlist_row_includes_new_playlists_without_static_ids() -> None:
    """Newly returned personal playlists are included without editing a hardcoded list."""
    p = provider()
    value = collection()
    p._client.get_library = AsyncMock(return_value=value)
    first = await p.get_recommendation_items("playlists")
    assert len(first) == 3
    value["user_playlists"].append({"id": "future-009", "title": "Future fixture"})
    second = await p.get_recommendation_items("playlists")
    assert len(second) == 4
    assert any(decode_key(x.item_id).item_id == "future-009" for x in second)
    p._client.get_track.assert_not_awaited()


async def test_client_discovery_is_cached_coalesced_and_paced(aiohttp_server: Any) -> None:
    """Only the two confirmed relative GET routes are used, without forced backend refresh."""
    calls: list[str] = []

    async def handle(request: web.Request) -> web.Response:
        calls.append(request.path_qs)
        assert request.cookies["jwt_access"] == "fixture-access"
        assert not request.query
        return web.json_response(snapshot())

    app = web.Application()
    app.router.add_get("/api/new", handle)
    app.router.add_get("/api/popular", handle)
    service = await aiohttp_server(app)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        client = LosslessClient(
            session,
            access_token=_FIXTURE_ACCESS,
            user_agent="fixture-client",
            base_url=str(service.make_url("/")),
            request_interval=0,
        )
        first, second = await asyncio.gather(
            client.get_discovery("new"), client.get_discovery("new")
        )
        first["tracks"].clear()
        assert second["tracks"]
        assert (await client.get_discovery("new"))["tracks"]
        await client.get_discovery("popular")
        with pytest.raises(ValueError, match="discovery"):
            await client.get_discovery("../me")
        assert calls == ["/api/new", "/api/popular"]
        await client.drain()


async def test_native_browse_retains_library_and_exposes_recommendations() -> None:
    """Use the pinned MA Browse implementation, including its recommendations subpaths."""
    p = provider()
    p._supported_features = {
        ProviderFeature.BROWSE,
        ProviderFeature.LIBRARY_ARTISTS,
        ProviderFeature.LIBRARY_ALBUMS,
        ProviderFeature.LIBRARY_TRACKS,
        ProviderFeature.LIBRARY_PLAYLISTS,
        ProviderFeature.RECOMMENDATIONS,
    }
    p._client.get_discovery = AsyncMock(return_value=snapshot())
    root = await p.browse(f"{p.instance_id}://")
    assert {x.item_id for x in root} == {
        "tracks",
        "artists",
        "albums",
        "playlists",
        "recommendations",
    }
    folders = await p.browse(f"{p.instance_id}://recommendations")
    assert [x.item_id for x in folders] == ["new", "popular", "playlists"]
    assert len(await p.browse(f"{p.instance_id}://recommendations/new")) == 2
