"""Regressions for actual public artwork routes and list-level track thumbnails."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import MediaType

from subscription_music_dev.lossless_catalog import parse_artwork
from tests.test_lossless_provider import _album_row, provider, row

# ruff: noqa: SLF001 - exercise real provider adapters with a synthetic API client

_ZVUK = "https://cdn-image.zvuk.com/pic?hash=abcdef0123456789&id=0008&size=300x300&type=release"


def test_observed_public_cdn_picture_route_is_preserved() -> None:
    """The real image-only route has query parameters and no file extension."""
    assert parse_artwork({"medium": _ZVUK}) == _ZVUK


def test_observed_yandex_picture_has_dimensions_not_a_file_extension() -> None:
    """Keep the actual public get-music-content route used by the other catalogue."""
    address = "https://music-avatars.music.yandex.net/get-music-content/123/fixture.a.8-1/600x600"
    assert parse_artwork({"medium": address}) == address
    assert parse_artwork(address + "?_token=fixture-only") is None
    assert (
        parse_artwork(address.replace("music.yandex.net", "music.yandex.net.example.org")) is None
    )


@pytest.mark.parametrize(
    "address",
    [
        "https://lossless.am/api/stream/track?_token=fixture-only",
        _ZVUK + "&_token=fixture-only",
        _ZVUK.replace("cdn-image.zvuk.com", "cdn-image.zvuk.com.example.org"),
        _ZVUK.replace("/pic?", "/api/stream?"),
        _ZVUK.replace("abcdef0123456789", "https%3A%2F%2Fexample.org%2Fa.mp3"),
        _ZVUK.replace("https://", "http://"),
    ],
)
def test_picture_route_does_not_allow_arbitrary_query_urls(address: str) -> None:
    """Recognizing one public CDN route must not expose arbitrary playback or proxy URLs."""
    assert parse_artwork(address) is None


async def test_track_lists_expose_the_album_cover_without_detail_requests() -> None:
    """The image must be on the Track itself in a serialized search/list response."""
    p = provider()
    item = row()
    item["album"] = {**_album_row(item_id="8"), "picture": {"medium": _ZVUK}}
    p._client.search = AsyncMock(return_value={"tracks": [item]})
    result = await p.search("Fixture", [MediaType.TRACK], 1)
    track = result.tracks[0]
    assert track.metadata.images
    assert track.metadata.images[0].path == _ZVUK
    serialized: dict[str, Any] = track.to_dict()
    assert serialized["metadata"]["images"][0]["path"] == _ZVUK
    assert track.album.metadata.images[0].path == _ZVUK
    p._client.get_track.assert_not_awaited()
