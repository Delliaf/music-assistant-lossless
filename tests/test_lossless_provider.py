"""Exercise the real provider against a synthetic, non-network API client."""

from types import SimpleNamespace
from typing import Any

# ruff: noqa: SLF001 - exercise provider internals through an explicit synthetic client
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from music_assistant_models.enums import (
    AlbumType,
    ContentType,
    ExternalID,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Album, Artist

import subscription_music_dev
from subscription_music_dev.client import LosslessError
from subscription_music_dev.lossless_catalog import TrackKey
from subscription_music_dev.provider import LosslessMusicProvider, decode_key, encode_key
from subscription_music_dev.source_search import SourceMode

_DEVICE_ID = UUID("365623b6-f71d-4ed1-bb60-e4e108986119")


def row(source: str = "main") -> dict[str, Any]:
    """Return a synthetic example of the observed catalogue shape."""
    return {
        "id": "0042",
        "source": source,
        "title": "Fixture recording",
        "duration": 30,
        "artists": [{"id": "7", "source": source, "name": "Fixture artist"}],
        "album": {"id": "8", "source": source, "title": "Fixture album"},
        "streaming_available": True,
    }


def provider() -> Any:
    """Initialize a provider with minimal stand-ins for read-only MA properties."""
    obj: Any = object.__new__(LosslessMusicProvider)
    obj.config = SimpleNamespace(instance_id="subscription_music_dev_test")
    obj.manifest = SimpleNamespace(domain="subscription_music_dev")
    obj._user_agent = "Fixture client"
    obj._device_id = _DEVICE_ID
    obj._client = SimpleNamespace(
        search=AsyncMock(),
        get_track=AsyncMock(),
        get_album=AsyncMock(),
        get_artist=AsyncMock(),
        stream_details=AsyncMock(),
    )
    return obj


def _artist_row(source: str = "main", item_id: str = "0007") -> dict[str, Any]:
    return {
        "id": item_id,
        "source": source,
        "name": "Fixture artist",
        "picture": {"medium": "https://images.example.org/artist.jpg"},
    }


def _album_row(source: str = "main", item_id: str = "0008") -> dict[str, Any]:
    return {
        "id": item_id,
        "source": source,
        "title": "Fixture album",
        "artists": [_artist_row(source)],
        "label": "Fixture label",
        "upc": "0001234567890",
        "explicit": False,
        "release": 946684800,
        "album_type": "single",
        "genre": {"name": "Pop"},
        "number_of_tracks": 3,
        "picture": {"medium": "https://images.example.org/cover.webp"},
    }


async def test_setup_advertises_only_tested_features(monkeypatch: pytest.MonkeyPatch) -> None:
    """The instance exposes implemented collection features without remote edit promises."""
    factory = Mock()
    monkeypatch.setattr(subscription_music_dev, "LosslessMusicProvider", factory)
    mass, manifest, config = (Mock() for _ in range(3))
    assert await subscription_music_dev.setup(mass, manifest, config) is factory.return_value
    factory.assert_called_once_with(
        mass,
        manifest,
        config,
        {
            ProviderFeature.SEARCH,
            ProviderFeature.ARTIST_TOPTRACKS,
            ProviderFeature.BROWSE,
            ProviderFeature.RECOMMENDATIONS,
            ProviderFeature.LIBRARY_ARTISTS,
            ProviderFeature.LIBRARY_ALBUMS,
            ProviderFeature.LIBRARY_TRACKS,
            ProviderFeature.LIBRARY_PLAYLISTS,
        },
    )


def test_exact_identity_roundtrip() -> None:
    """Keep zeroes and source namespaces instead of collapsing equal numeric IDs."""
    assert decode_key(encode_key("main", "0042")) == TrackKey("main", "0042")
    assert encode_key("main", "0042") != encode_key("alt2", "0042")
    for value in ("", "not-json", "..", "[]", "A" * 2050):
        with pytest.raises(MediaNotFoundError):
            decode_key(value)


async def test_real_search_maps_tracks_without_stream_urls() -> None:
    """Search maps source-specific rows without service URLs or speculative capabilities."""
    p = provider()
    p._client.search.return_value = {"tracks": [row(), row("alt2")]}
    results = await p.search("Fixture", [MediaType.TRACK], 2)
    assert len(results.tracks) == 2
    assert {decode_key(t.item_id).source for t in results.tracks} == {"main", "alt2"}
    assert p.is_streaming_provider
    assert p.supported_media_types == {
        MediaType.TRACK,
        MediaType.ALBUM,
        MediaType.ARTIST,
        MediaType.PLAYLIST,
    }
    assert results.tracks[0].artists[0].name == "Fixture artist"
    assert all(m.url is None for t in results.tracks for m in t.provider_mappings)
    unsupported = await p.search("Fixture", [MediaType.PLAYLIST])
    assert not unsupported.playlists
    assert p._client.search.await_count == 1


async def test_search_deduplicates_before_limiting_each_requested_type() -> None:
    """IDs with leading zeroes, equal titles and separate sources survive exact deduplication."""
    p = provider()
    p._client.search.return_value = {
        "tracks": [row(), {**row(), "title": "Duplicate"}, row("alt2"), {**row(), "id": "42"}],
        "albums": [_album_row(), _album_row(), _album_row("alt2"), _album_row(item_id="8")],
        "artists": [_artist_row(), _artist_row(), _artist_row("alt2"), _artist_row(item_id="7")],
        "playlists": [{"id": "9"}],
        "top_hit": row("other"),
    }
    result = await p.search("Fixture", [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST], 3)
    assert [t.name for t in result.tracks] == ["Fixture recording"] * 3
    assert [decode_key(t.item_id) for t in result.tracks] == [
        TrackKey("main", "0042"),
        TrackKey("alt2", "0042"),
        TrackKey("main", "42"),
    ]
    assert [decode_key(a.item_id) for a in result.albums] == [
        TrackKey("main", "0008"),
        TrackKey("alt2", "0008"),
        TrackKey("main", "8"),
    ]
    assert [decode_key(a.item_id) for a in result.artists] == [
        TrackKey("main", "0007"),
        TrackKey("alt2", "0007"),
        TrackKey("main", "7"),
    ]
    p._client.search.assert_awaited_once_with("Fixture", SourceMode.BOTH)
    types = [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST, MediaType.PLAYLIST]
    limited = await p.search("Fixture", types, 2)
    assert len(limited.tracks) == 2
    assert len(limited.albums) == 2
    assert len(limited.artists) == 2
    assert not limited.playlists
    p._client.get_album.assert_not_awaited()
    p._client.get_artist.assert_not_awaited()


async def test_search_parses_only_requested_types() -> None:
    """Unrequested payloads need not conform to the supported catalogue schemas."""
    p = provider()
    p._client.search.return_value = {"tracks": None, "albums": [_album_row()], "artists": None}
    result = await p.search("Fixture", [MediaType.ALBUM, MediaType.PLAYLIST])
    assert len(result.albums) == 1
    assert not result.tracks
    assert not result.artists
    assert not result.playlists
    assert not (await p.search("  ", [MediaType.ALBUM])).albums
    assert not (await p.search("Fixture", [MediaType.ALBUM], 0)).albums
    assert not (await p.search("Fixture", [])).albums
    p._client.search.assert_awaited_once()
    with pytest.raises(ResourceTemporarilyUnavailable, match="metadata"):
        await p.search("Fixture", [MediaType.ARTIST])


async def test_full_catalogue_models_do_not_serialize_audio_addresses() -> None:
    """Map pinned model fields and public artwork, never private playback data."""
    p = provider()
    private = "https://lossless.am/api/stream/track?_token=fixture-only"
    artist_row = {**_artist_row(), "url": private, "preview": private}
    album_row = {
        **_album_row(),
        "artists": [artist_row],
        "url": private,
        "picture": {"medium": private, "big": "https://images.example.org/cover.webp"},
    }
    track_row = {
        **row(),
        "artists": [artist_row],
        "album": album_row,
        "explicit": True,
        "genre": "Pop",
        "isrc": "USAAA0100001",
        "disc_number": 2,
        "track_number": 4,
        "stream_url": private,
        "preview": private,
        "streaming_available": False,
    }
    p._client.get_artist.return_value = {"artist": artist_row, "tracks": []}
    p._client.get_album.return_value = {"album": album_row, "tracks": []}
    p._client.get_track.return_value = {"tracks": [track_row]}
    album = await p.get_album(encode_key("main", "0008"))
    artist = await p.get_artist(encode_key("main", "0007"))
    track = await p.get_track(encode_key("main", "0042"))
    assert isinstance(album, Album)
    assert isinstance(artist, Artist)
    assert album.album_type == AlbumType.SINGLE
    assert album.year == 2000
    assert album.metadata.explicit is False
    assert album.metadata.label == "Fixture label"
    assert album.metadata.genres == {"Pop"}
    assert (ExternalID.BARCODE, "0001234567890") in album.external_ids
    assert album.artists[0].item_id == artist.item_id
    assert album.metadata.images
    assert artist.metadata.images
    assert album.metadata.images[0].path == "https://images.example.org/cover.webp"
    assert artist.metadata.images[0].path == "https://images.example.org/artist.jpg"
    assert track.album.item_id == album.item_id
    assert track.artists[0].item_id == artist.item_id
    assert (track.disc_number, track.track_number, track.duration) == (2, 4, 30)
    assert (ExternalID.ISRC, "USAAA0100001") in track.external_ids
    assert track.metadata.genres == {"Pop"}
    assert track.metadata.explicit is True
    assert not next(iter(track.provider_mappings)).available
    for model in (album, artist, track):
        assert "fixture-only" not in repr(model.to_dict())
        assert next(iter(model.provider_mappings)).url is None
    with pytest.raises(MediaNotFoundError, match="unavailable"):
        await p.get_stream_details(track.item_id, MediaType.TRACK)
    p._client.stream_details.assert_not_awaited()


async def test_album_tracks_returns_only_exact_members_in_disc_order() -> None:
    """Deduplicate album tracks and use disc/track position rather than ranking or title."""
    p = provider()
    base = {**row("alt2"), "album": {"id": "0008"}}
    first = {**base, "disc_number": 1, "track_number": 2}
    second = {**base, "id": "42", "disc_number": 1, "track_number": 3}
    last = {**base, "id": "0003", "disc_number": 2, "track_number": 1}
    p._client.get_album.return_value = {
        "album": _album_row("alt2"),
        "tracks": [last, second, first, last],
    }
    album_id = encode_key("alt2", "0008")
    tracks = await p.get_album_tracks(album_id)
    assert [decode_key(t.item_id) for t in tracks] == [
        TrackKey("alt2", "0042"),
        TrackKey("alt2", "42"),
        TrackKey("alt2", "0003"),
    ]
    assert all(t.album.item_id == album_id for t in tracks)
    assert all(t.album.name == "Fixture album" for t in tracks)
    p._client.get_album.assert_awaited_once_with("alt2", "0008")
    p._client.get_track.assert_not_awaited()


@pytest.mark.parametrize(
    "variant", ["other-album", "other-album-source", "other-track-source", "missing-album"]
)
async def test_album_tracks_rejects_nonmembers_even_with_duplicate_id(variant: str) -> None:
    """Check every raw row before deduplication, including the nested album source."""
    p = provider()
    good = {**row(), "album": _album_row()}
    bad = {
        "other-album": {**good, "album": _album_row(item_id="8")},
        "other-album-source": {**good, "album": _album_row("alt2")},
        "other-track-source": {**good, "source": "alt2"},
        "missing-album": {**good, "album": None},
    }[variant]
    p._client.get_album.return_value = {"album": _album_row(), "tracks": [good, bad]}
    with pytest.raises(ResourceTemporarilyUnavailable, match="metadata"):
        await p.get_album_tracks(encode_key("main", "0008"))


async def test_artist_top_tracks_preserves_endpoint_ranking() -> None:
    """Use the artist's track list without requesting or mapping discography pages."""
    p = provider()
    first, second = {**row(), "id": "0077", "track_number": 9}, {**row(), "track_number": 1}
    p._client.get_artist.return_value = {
        "artist": _artist_row(),
        "tracks": [first, second, first],
        "discography": {"total": 50, "groups": [{"items": [], "total": 50}]},
    }
    tracks = await p.get_artist_toptracks(encode_key("main", "0007"))
    assert [decode_key(t.item_id).item_id for t in tracks] == ["0077", "0042"]
    p._client.get_artist.assert_awaited_once_with("main", "0007")
    p._client.get_album.assert_not_awaited()
    p._client.get_track.assert_not_awaited()
    p._client.get_artist.return_value["tracks"] = [row("alt2")]
    with pytest.raises(ResourceTemporarilyUnavailable, match="metadata"):
        await p.get_artist_toptracks(encode_key("main", "0007"))


@pytest.mark.parametrize(
    ("kind", "method", "item_id", "make_row"),
    [
        ("artist", "get_artist", "0007", _artist_row),
        ("artist", "get_artist_toptracks", "0007", _artist_row),
        ("album", "get_album", "0008", _album_row),
        ("album", "get_album_tracks", "0008", _album_row),
    ],
)
async def test_detail_identity_and_removal(
    kind: str, method: str, item_id: str, make_row: Any
) -> None:
    """Wrong identities and malformed detail are not the same as a deleted item."""
    p = provider()
    get_detail = getattr(p, method)
    request = getattr(p._client, f"get_{kind}")
    identity = encode_key("main", item_id)
    with pytest.raises(MediaNotFoundError, match="identity"):
        await get_detail("bad-id")
    request.assert_not_awaited()
    invalid_responses: tuple[dict[str, object], ...] = (
        {},
        {kind: []},
        {kind: make_row("alt2")},
        {kind: make_row(item_id=item_id.lstrip("0"))},
        {kind: None, "error": "internal failure"},
    )
    for invalid in invalid_responses:
        request.return_value = invalid
        with pytest.raises(ResourceTemporarilyUnavailable, match="metadata"):
            await get_detail(identity)
    for absent in (None, {**make_row(), "deleted": True}, {**make_row(), "available": False}):
        request.return_value = {kind: absent}
        with pytest.raises(MediaNotFoundError, match="not found"):
            await get_detail(identity)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, LoginFailed),
        (403, LoginFailed),
        (404, MediaNotFoundError),
        (410, MediaNotFoundError),
        (429, ResourceTemporarilyUnavailable),
        (503, ResourceTemporarilyUnavailable),
    ],
)
async def test_service_failures_are_distinguished_and_redacted(
    status: int, expected: type[Exception]
) -> None:
    """Preserve status categories across the MA boundary without private URLs or response text."""
    p = provider()
    p._client.get_album.side_effect = LosslessError("private-fixture-address", status=status)
    with pytest.raises(expected) as caught:
        await p.get_album(encode_key("main", "0008"))
    assert "private-fixture-address" not in str(caught.value)


async def test_stream_preserves_mp4_transport_and_exact_copy() -> None:
    """A FLAC codec within MP4 must not force a raw FLAC demuxer."""
    p = provider()
    identity = encode_key("alt2", "0042")
    p._client.get_track.return_value = {"tracks": [row("alt2")]}
    p._client.stream_details.return_value = (
        "https://lossless.am/api/stream/track?_token=fixture",
        {
            "Content-Type": "audio/mp4",
            "X-Track-Container": "flac",
            "X-Track-Samplerate": "44.1",
            "X-Track-Bits-Per-Sample": "16",
            "X-Track-Channels": "2",
            "Content-Range": "bytes 0-63/1000",
        },
    )
    details = await p.get_stream_details(identity, MediaType.TRACK)
    p._client.stream_details.assert_awaited_once_with("alt2", "0042", device_id=_DEVICE_ID)
    assert details.audio_format.content_type == ContentType.MP4
    assert details.audio_format.codec_type == ContentType.FLAC
    assert details.audio_format.sample_rate == 44100
    assert details.stream_type == StreamType.HTTP
    assert details.path == "https://lossless.am/api/stream/track?_token=fixture"
    assert details.can_seek
    assert details.extra_input_args == ["-user_agent", "Fixture client"]


async def test_native_mp3_reports_response_format_without_transcoding() -> None:
    """Use the returned MIME and bitrate, not any value implied by the preference."""
    p = provider()
    p._source_mode = SourceMode.MAIN  # A previously selected alt2 track stays on alt2.
    p._client.get_track.return_value = {"tracks": [row("alt2")]}
    p._client.stream_details.return_value = (
        "https://lossless.am/api/stream/track?_token=fixture",
        {
            "Content-Type": "audio/mpeg",
            "X-Track-Bitrate": "320",
            "X-Track-Samplerate": "44.1",
            "X-Track-Channels": "2",
        },
    )
    details = await p.get_stream_details(encode_key("alt2", "0042"), MediaType.TRACK)
    p._client.stream_details.assert_awaited_once_with("alt2", "0042", device_id=_DEVICE_ID)
    assert details.stream_type == StreamType.HTTP
    assert details.audio_format.content_type == ContentType.MP3
    assert details.audio_format.codec_type == ContentType.MP3
    assert details.audio_format.bit_rate == 320
    assert details.audio_format.sample_rate == 44100
    assert details.audio_format.channels == 2


async def test_stream_without_registered_device_does_not_fall_back_to_account() -> None:
    """An incomplete initialization cannot produce an account-default URL."""
    p = provider()
    p._device_id = None
    with pytest.raises(ResourceTemporarilyUnavailable, match="device is not configured"):
        await p.get_stream_details(encode_key("alt2", "0042"), MediaType.TRACK)
    p._client.get_track.assert_not_awaited()
    p._client.stream_details.assert_not_awaited()


async def test_identity_mismatch_fails_closed() -> None:
    """Do not silently substitute another source or another master."""
    p = provider()
    p._client.get_track.return_value = {"tracks": [row("alt2")]}
    with pytest.raises(ResourceTemporarilyUnavailable):
        await p.get_track(encode_key("main", "0042"))
    p._client.stream_details.assert_not_awaited()
