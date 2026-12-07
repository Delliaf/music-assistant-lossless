"""Exercise native collection adapters, playlist ordering and MA's actual library DB."""

# ruff: noqa: SLF001 - exercise provider and real MA fixture setup boundaries

from __future__ import annotations

from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import aiohttp
import pytest
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.errors import ResourceTemporarilyUnavailable

from subscription_music_dev.client import LosslessClient
from subscription_music_dev.provider import decode_key, encode_key
from tests import DOMAIN
from tests.test_lossless_provider import _album_row, _artist_row, provider, row
from tests.test_setup_engine import _BUNDLE, _response


def saved(item: dict[str, Any]) -> dict[str, Any]:
    """Use the real service wrapper with synthetic catalogue metadata only."""
    return {"external": False, "item": item, "added_at": 1700000000.0}


def collection() -> dict[str, Any]:
    """Return independently observed collection fields with no private fixture data."""
    return {
        "artists": [saved(_artist_row())],
        "albums": [saved(_album_row())],
        "playlists": [saved({"id": "0009", "source": "main", "title": "Saved fixture"})],
        "user_playlists": [{"id": "own-0009", "title": "Owned fixture", "number_of_tracks": 2}],
    }


async def test_collection_generators_use_saved_items_and_native_browse() -> None:
    """Only saved items are emitted; the standard MA root provides all four categories."""
    p = provider()
    p._supported_features = {
        ProviderFeature.BROWSE,
        ProviderFeature.LIBRARY_ARTISTS,
        ProviderFeature.LIBRARY_ALBUMS,
        ProviderFeature.LIBRARY_TRACKS,
        ProviderFeature.LIBRARY_PLAYLISTS,
    }
    p._client.get_library = AsyncMock(return_value=collection())
    p._client.get_liked_tracks = AsyncMock(
        return_value={"tracks": [saved(row()), saved(row("alt2"))]}
    )
    tracks = [x async for x in p.get_library_tracks()]
    assert [decode_key(x.item_id).source for x in tracks] == ["main", "alt2"]
    assert len([x async for x in p.get_library_artists()]) == 1
    assert len([x async for x in p.get_library_albums()]) == 1
    playlists = [x async for x in p.get_library_playlists()]
    assert [decode_key(x.item_id).source for x in playlists] == ["main", "account", "account"]
    assert playlists[-1].name == "Liked tracks"
    assert all(not x.is_editable for x in playlists)
    folders = await p.browse(f"{p.instance_id}://")
    assert {x.item_id for x in folders} == {"tracks", "artists", "albums", "playlists"}
    p._client.search.assert_not_awaited()
    p._client.get_track.assert_not_awaited()


async def test_playlist_positions_preserve_repeated_tracks_and_source() -> None:
    """Owned playlists may mix sources; catalogue playlists retain their own source."""
    p = provider()
    rows = [row(), row("alt2"), row()]
    p._client.get_user_playlist = AsyncMock(
        return_value={
            "playlist": {"id": "own-0009", "title": "Fixture"},
            "tracks": [saved(x) for x in rows],
        }
    )
    key = encode_key("account", "own-0009")
    assert (await p.get_playlist(key)).item_id == key
    tracks = await p.get_playlist_tracks(key)
    assert [x.position for x in tracks] == [1, 2, 3]
    assert tracks[0].item_id == tracks[2].item_id
    assert tracks[0].item_id != tracks[1].item_id
    assert not await p.get_playlist_tracks(key, page=1)
    p._client.get_catalog_playlist = AsyncMock(
        return_value={
            "playlist": {"id": "0009", "source": "main", "title": "Fixture"},
            "tracks": rows,
        }
    )
    with pytest.raises(ResourceTemporarilyUnavailable, match="metadata"):
        await p.get_playlist_tracks(encode_key("main", "0009"))


async def test_bad_library_is_not_a_successful_empty_snapshot() -> None:
    """A malformed or failed category is raised before a generator yields any items."""
    p = provider()
    p._client.get_liked_tracks = AsyncMock(return_value={"tracks": [saved(row()), {"item": {}}]})
    with pytest.raises(ResourceTemporarilyUnavailable, match="metadata"):
        _ = [x async for x in p.get_library_tracks()]
    p._client.get_library = AsyncMock(
        return_value={"error": "fixture-private-error", "artists": []}
    )
    with pytest.raises(ResourceTemporarilyUnavailable) as caught:
        _ = [x async for x in p.get_library_artists()]
    assert "fixture-private-error" not in str(caught.value)


async def test_real_ma_sync_is_idempotent_and_failed_snapshot_cannot_prune(
    mass: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Import through real MA sync/database; keep mappings after a failed later fetch."""
    device: dict[str, Any] = {}
    state = {"fail": False}
    item = row()
    item["album"] = _album_row(item_id="8")
    item["artists"] = [_artist_row(item_id="7")]
    original_init = LosslessClient.__init__

    def no_wait_init(self: LosslessClient, *args: Any, **kwargs: Any) -> None:
        kwargs["request_interval"] = 0
        original_init(self, *args, **kwargs)

    async def request(method: str, url: str, **kwargs: Any) -> Any:
        path = urlsplit(url).path
        if path.startswith("/api/devices/"):
            if method == "PUT":
                device.update(kwargs["json"])
            if not device:
                return _response(404)
            return _response(200, {"device": {**device, "device_id": path.rsplit("/", 1)[-1]}})
        if path == "/api/me/playlists/liked" and state["fail"]:
            return _response(503, {"error": "fixture-private-error"})
        bodies = {
            "/api/me": {"user": {"id": 7, "alternative_search": False}},
            "/api/me/library": collection(),
            "/api/me/playlists/liked": {"tracks": [saved(deepcopy(item))]},
            "/api/track/0042": {"tracks": [item]},
            "/api/album/8": {"album": item["album"], "tracks": [item]},
            "/api/artist/7": {"artist": item["artists"][0], "tracks": [item]},
        }
        if path not in bodies:
            raise AssertionError(f"Unexpected fixture HTTP path: {path}")
        return _response(200, bodies[path])

    monkeypatch.setattr(LosslessClient, "__init__", no_wait_init)
    monkeypatch.setattr(aiohttp.ClientSession, "request", AsyncMock(side_effect=request))
    monkeypatch.setattr(mass.music, "schedule_provider_sync", AsyncMock())
    config = await mass.config._create_provider_instance(
        DOMAIN, {}, setup_data={"session_json": _BUNDLE}
    )
    p = mass.get_provider(config.instance_id)
    assert p is not None
    await p.sync_library(MediaType.TRACK)
    first = await mass.music.tracks.library_items(provider=p.instance_id, summary=False)
    assert len(first) == 1
    assert any(m.item_id == encode_key("main", "0042") for m in first[0].provider_mappings)
    await p.sync_library(MediaType.TRACK)
    second = await mass.music.tracks.library_items(provider=p.instance_id, summary=False)
    assert [x.item_id for x in second] == [x.item_id for x in first]
    state["fail"] = True
    with pytest.raises(ResourceTemporarilyUnavailable):
        await p.sync_library(MediaType.TRACK)
    kept = await mass.music.tracks.library_items(provider=p.instance_id, summary=False)
    assert [x.item_id for x in kept] == [x.item_id for x in first]
