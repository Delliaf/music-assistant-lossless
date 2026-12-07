"""Offline tests for the personal-library read contract."""

from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

_ROOT = Path(os.environ.get("LOSSLESS_TEST_ROOT", Path(__file__).parents[1]))


def _load_module(name: str, relative_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_client_module = _load_module(
    "lossless_library_client_under_test", "subscription_music_dev/client.py"
)
_library_module = _load_module(
    "lossless_library_parser_under_test", "subscription_music_dev/library.py"
)
LosslessClient = _client_module.LosslessClient
LibraryError = _library_module.LibraryError
parse_owned_playlists = _library_module.parse_owned_playlists
unwrap_saved = _library_module.unwrap_saved

REQUESTS = web.AppKey("requests", list[tuple[str, str]])
NO_ACCESS_VALUE = ""


@pytest.fixture
async def service(aiohttp_server: Any) -> Any:
    """Start a local HTTP server; never contact the Lossless.am service."""
    app = web.Application()
    app[REQUESTS] = []

    async def library(request: web.Request) -> web.Response:
        app[REQUESTS].append((request.method, request.path_qs))
        if request.path == "/api/me/library":
            return web.json_response({"albums": [], "artists": [], "playlists": []})
        if request.path == "/api/me/playlists/liked":
            return web.json_response({"tracks": []})
        if request.path == "/api/me/playlists":
            return web.json_response({"playlists": []})
        if request.path.startswith("/api/me/playlists/"):
            return web.json_response(
                {"playlist": {"id": request.match_info["playlist_id"]}, "tracks": []}
            )
        if request.path.startswith("/api/playlist/"):
            return web.json_response(
                {
                    "playlist": {
                        "id": request.match_info["item_id"],
                        "source": request.query["source"],
                    }
                }
            )
        if request.path.startswith("/api/album/"):
            return web.json_response(
                {
                    "album": {
                        "id": request.match_info["item_id"],
                        "source": request.query["source"],
                    },
                    "tracks": [],
                }
            )
        raise AssertionError(f"Unexpected path: {request.path}")

    app.router.add_get("/api/me/library", library)
    app.router.add_get("/api/me/playlists/liked", library)
    app.router.add_get("/api/me/playlists", library)
    app.router.add_get("/api/me/playlists/{playlist_id}", library)
    app.router.add_get("/api/playlist/{item_id}", library)
    app.router.add_get("/api/album/{item_id}", library)
    return await aiohttp_server(app)


@pytest.fixture
async def client(service: Any) -> Any:
    """Create a paced client against the local fixture service."""
    async with aiohttp.ClientSession() as session:
        yield LosslessClient(
            session,
            access_token=NO_ACCESS_VALUE,
            user_agent="offline-test/1.0",
            base_url=str(service.make_url("/")),
            request_interval=0,
        )


@pytest.mark.asyncio
async def test_personal_collection_reads_are_cached_and_coalesced(
    client: Any, service: Any
) -> None:
    """Use the observed read endpoints, cache results, and coalesce concurrent reads."""
    first, second = await asyncio.gather(client.get_library(), client.get_library())
    first["albums"].append("local mutation")
    assert await client.get_library() == {"albums": [], "artists": [], "playlists": []}
    liked, owned = await asyncio.gather(client.get_liked_tracks(), client.get_user_playlist("0007"))
    assert liked == {"tracks": []}
    assert owned == {"playlist": {"id": "0007"}, "tracks": []}
    assert second == {"albums": [], "artists": [], "playlists": []}
    assert service.app[REQUESTS] == [
        ("GET", "/api/me/library"),
        ("GET", "/api/me/playlists/liked"),
        ("GET", "/api/me/playlists/0007"),
    ]


@pytest.mark.asyncio
async def test_user_playlist_rejects_blank_and_dot_identifiers_before_http(
    client: Any, service: Any
) -> None:
    """Reject path traversal-like dot IDs before issuing a request."""
    for value in ("", " ", ".", "..", " . ", " .. "):
        with pytest.raises(_client_module.LosslessError):
            await client.get_user_playlist(value)
    assert service.app[REQUESTS] == []


@pytest.mark.asyncio
async def test_catalog_playlist_uses_confirmed_catalog_detail_route(
    client: Any, service: Any
) -> None:
    """Use the confirmed /api/playlist/{id}?source=... metadata route."""
    result = await client.get_catalog_playlist("main", "0007")
    assert result == {"playlist": {"id": "0007", "source": "main"}}
    assert service.app[REQUESTS] == [("GET", "/api/playlist/0007?source=main")]


def _wrapped(item_id: object = "0007", *, source: object = "main") -> dict[str, Any]:
    return {"external": False, "item": {"id": item_id, "source": source, "title": "Synthetic"}}


def test_unwrap_saved_preserves_order_duplicates_and_string_ids() -> None:
    """Return unwrapped metadata without deduplicating or normalizing IDs."""
    wrappers = [_wrapped(), _wrapped()]
    result = unwrap_saved({"albums": wrappers}, "albums")
    assert result == [x["item"] for x in wrappers]
    assert result[0]["id"] == "0007"
    assert result[0] is not wrappers[0]["item"]


async def test_collection_invalidation_clears_only_collection_snapshots(
    client: Any, service: Any
) -> None:
    """Refresh personal snapshots while keeping an unrelated cached detail entry."""
    await client.get_library()
    await client.get_liked_tracks()
    await client.get_user_playlist("0007")
    await client.get_catalog_playlist("main", "0007")
    unrelated = await client.get_album("main", "0007")

    client.invalidate_collection_cache()

    assert await client.get_album("main", "0007") == unrelated
    await client.get_library()
    await client.get_liked_tracks()
    await client.get_user_playlist("0007")
    await client.get_catalog_playlist("main", "0007")
    assert service.app[REQUESTS] == [
        ("GET", "/api/me/library"),
        ("GET", "/api/me/playlists/liked"),
        ("GET", "/api/me/playlists/0007"),
        ("GET", "/api/playlist/0007?source=main"),
        ("GET", "/api/album/0007?source=main"),
        ("GET", "/api/me/library"),
        ("GET", "/api/me/playlists/liked"),
        ("GET", "/api/me/playlists/0007"),
        ("GET", "/api/playlist/0007?source=main"),
    ]


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        (None, "albums"),
        ({"albums": []}, "artists"),
        ({"albums": None}, "albums"),
        ({"error": "failed", "albums": []}, "albums"),
        ({"incomplete": True, "albums": []}, "albums"),
        ({"has_more": True, "albums": []}, "albums"),
        ({"next_cursor": "page-2", "albums": []}, "albums"),
        ({"albums": [None]}, "albums"),
        ({"albums": [{"external": 0, "item": {"id": "x", "source": "main"}}]}, "albums"),
        ({"albums": [{"external": False, "item": {"id": "x"}}]}, "albums"),
        ({"albums": [_wrapped(source="")]}, "albums"),
        ({"albums": [_wrapped(item_id=" ")]}, "albums"),
        ({"albums": [_wrapped(item_id=True)]}, "albums"),
    ],
)
def test_unwrap_saved_rejects_malformed_or_incomplete_contracts(
    payload: object, field: str
) -> None:
    """Do not turn malformed or explicitly partial envelopes into false empty lists."""
    with pytest.raises(LibraryError):
        unwrap_saved(payload, field)


def test_unwrap_saved_accepts_explicit_false_completeness_markers() -> None:
    """False completeness markers and an empty required list represent a valid empty result."""
    assert (
        unwrap_saved(
            {"albums": [], "error": None, "incomplete": False, "has_more": False}, "albums"
        )
        == []
    )


def test_parse_owned_playlists_validates_descriptors_and_omits_author_identity() -> None:
    """Keep public descriptor metadata but never propagate author identity fields."""
    descriptor: dict[str, Any] = {
        "id": "0007",
        "title": "Synthetic playlist",
        "description": "Synthetic description",
        "picture": None,
        "number_of_tracks": 2,
        "created_at": 1700000000.0,
        "author": {},
    }
    result = parse_owned_playlists({"user_playlists": [descriptor]})
    assert result == [{key: value for key, value in descriptor.items() if key != "author"}]
    assert "author" not in result[0]
    assert result[0]["id"] == "0007"
    assert parse_owned_playlists({"playlists": []}, field="playlists") == []


@pytest.mark.parametrize(
    "descriptor",
    [
        None,
        {"id": "0007"},
        {"id": "", "title": "Synthetic"},
        {"id": True, "title": "Synthetic"},
        {"id": "0007", "title": " "},
        {"id": "0007", "title": "Synthetic", "number_of_tracks": -1},
        {"id": "0007", "title": "Synthetic", "number_of_tracks": True},
    ],
)
def test_parse_owned_playlists_rejects_invalid_descriptors(descriptor: object) -> None:
    """Reject absent required fields, boolean IDs, and invalid counts."""
    with pytest.raises(LibraryError):
        parse_owned_playlists({"user_playlists": [descriptor]})


def test_parse_owned_playlists_rejects_incomplete_envelope() -> None:
    """A playlist list must be present in a complete object envelope."""
    with pytest.raises(LibraryError):
        parse_owned_playlists({"error": "failed", "user_playlists": []})
    with pytest.raises(LibraryError):
        parse_owned_playlists({"user_playlists": []}, field="playlists")
