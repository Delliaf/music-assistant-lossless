"""Exercise catalogue parsing with offline examples of the observed JSON shape."""

import importlib.util
from pathlib import Path

import pytest

_CATALOG_PATH = Path(__file__).parents[1] / "subscription_music_dev" / "lossless_catalog.py"
_SPEC = importlib.util.spec_from_file_location("lossless_catalog_under_test", _CATALOG_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
_CATALOG = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CATALOG)
CatalogError = _CATALOG.CatalogError
TrackKey = _CATALOG.TrackKey
parse_track_detail = _CATALOG.parse_track_detail
parse_tracks = _CATALOG.parse_tracks


def _row(source: str = "main", item_id: int | str = 42) -> dict[str, object]:
    return {
        "source": source,
        "id": item_id,
        "title": "Test recording",
        "artists": [{"id": "0007", "name": "Test artist"}],
        "album": {"id": "0008", "title": "Test release"},
        "duration": 181,
        "isrc": None,
        "streaming_available": False,
    }


def test_source_is_part_of_identity() -> None:
    """Equal IDs across sources do not identify one catalogue copy."""
    rows = [_row(), _row("alt2"), _row(), _row(item_id="0042")]
    tracks = parse_tracks({"tracks": rows})
    assert [track.key for track in tracks] == [
        TrackKey("main", "42"),
        TrackKey("alt2", "42"),
        TrackKey("main", "0042"),
    ]
    assert tracks[0].title == "Test recording"
    assert [a.name for a in tracks[0].artists] == ["Test artist"]
    assert [a.key for a in tracks[0].artists] == [TrackKey("main", "0007")]
    assert tracks[0].album.title == "Test release"
    assert tracks[0].album.key == TrackKey("main", "0008")
    assert tracks[0].duration == 181
    assert tracks[0].available is False
    assert tracks[0].isrc is None


def test_detail_rejects_another_copy() -> None:
    """Detail lookup never substitutes a copy from another source."""
    key = TrackKey("main", "42")
    assert parse_track_detail({"tracks": []}, key) is None
    track = parse_track_detail({"tracks": [_row()]}, key)
    assert track is not None
    assert track.key == key
    with pytest.raises(CatalogError, match="identity"):
        parse_track_detail({"tracks": [_row("alt2")]}, key)


def test_empty_response_is_not_schema_drift() -> None:
    """An empty list is valid; a missing list is not a search result."""
    assert parse_tracks({"tracks": []}) == []
    with pytest.raises(CatalogError, match="tracks array"):
        parse_tracks({"error": "unauthorized"})
    with pytest.raises(CatalogError, match="source"):
        parse_tracks({"tracks": [{**_row(), "source": None}]})


def test_track_detail_rejects_error_envelopes_and_wrong_tombstones() -> None:
    """Only a tombstone with the requested identity represents a removed item."""
    key = TrackKey("main", "0042")
    removed = {"id": "0042", "source": "main", "deleted": True}
    assert parse_track_detail({"tracks": [removed]}, key) is None
    with pytest.raises(CatalogError, match="identity"):
        parse_track_detail({"tracks": [{**removed, "source": "alt2"}]}, key)
    with pytest.raises(CatalogError, match="Conflicting"):
        parse_track_detail({"tracks": [removed, _row(item_id="0042")]}, key)
    with pytest.raises(CatalogError, match="Invalid tracks response"):
        parse_track_detail({"tracks": [], "error": "upstream failed"}, key)


def test_unknown_optional_fields_are_not_guessed() -> None:
    """Unknown stream availability and duration remain unknown."""
    row = {**_row(), "duration": True, "streaming_available": None, "album": None}
    track = parse_tracks({"tracks": [row]})[0]
    assert track.duration is None
    assert track.available is None
    assert track.album is None


@pytest.mark.parametrize(
    "picture",
    [
        "https://lossless.am/api/stream/track.jpg",
        "https://cdn.example.org/path/preview.mp3",
        "https://cdn.example.org/image.jpg?X-Amz-Signature=abc",
        "https://cdn.example.org/image%3fsignature.jpg",
        "https://cdn.example.org/%2570review.jpg",
        "https://cdn.example.org/defaultArtistImage.jpg",
        "https://127.0.0.1/image.jpg",
        "https://service.local/image.jpg",
        "https://name:password@cdn.example.org/image.jpg",
        "//cdn.example.org/image.jpg",
        "file:///image.jpg",
        "/img/../../api/private.jpg",
    ],
)
def test_pictures_reject_nonpublic_or_nonartwork_addresses(picture: str) -> None:
    """Untrusted picture fields cannot export signed audio, credentials or local paths."""
    payload = {"artists": [{"source": "main", "id": "0007", "name": "A", "picture": picture}]}
    assert _CATALOG.parse_artists(payload)[0].picture is None


def test_name_only_credits_do_not_create_catalogue_ids() -> None:
    """An unidentified embedded credit or album is not a resolvable media item."""
    track = parse_tracks(
        {"tracks": [{**_row(), "artists": [{"name": "Artist"}], "album": {"title": "Album"}}]}
    )[0]
    assert not track.artists
    assert track.album is None


def test_album_tracks_use_verified_parent_for_id_only_album_references() -> None:
    """Validate literal membership before assigning the authoritative album metadata."""
    key = TrackKey("main", "0008")
    album = _CATALOG.parse_album_detail(
        {"album": {"id": "0008", "source": "main", "title": "Release"}}, key
    )
    assert album is not None
    first = {**_row(item_id="003"), "album": {"id": "0008"}, "track_number": 1}
    second = {**first, "id": "3", "track_number": 2}
    tracks = _CATALOG.parse_album_tracks({"tracks": [second, first, first]}, album)
    assert [track.key.item_id for track in tracks] == ["003", "3"]
    assert all(track.album is album for track in tracks)
    foreign = {**first, "album": {"id": "0008", "source": "alt2"}}
    with pytest.raises(CatalogError, match="belong"):
        _CATALOG.parse_album_tracks({"tracks": [first, foreign]}, album)
