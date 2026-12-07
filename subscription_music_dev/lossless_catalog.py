"""Parse the observed Lossless.am web catalogue without handling login or playback."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import cast
from urllib.parse import parse_qsl, unquote, urlsplit

_IMAGE_PATH = re.compile(r"\.(?:avif|gif|jpe?g|png|webp)$", re.IGNORECASE)
_IMAGE_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}")
_NON_ARTWORK = re.compile(
    r"stream|preview|token|signature|placeholder|defaultimages|defaultartistimage"
)


class CatalogError(ValueError):
    """Lossless.am returned data that violates the observed catalogue contract."""


@dataclass(frozen=True, slots=True)
class TrackKey:
    """Identify an item within one service catalogue namespace and media type."""

    source: str
    item_id: str


@dataclass(frozen=True, slots=True)
class CatalogArtist:
    """An identified artist and optional public artwork."""

    key: TrackKey
    name: str
    picture: str | None


@dataclass(frozen=True, slots=True)
class CatalogAlbum:
    """An identified release with only catalogue metadata."""

    key: TrackKey
    title: str
    artists: tuple[CatalogArtist, ...]
    upc: str | None
    picture: str | None
    explicit: bool | None
    label: str | None
    release: int | None
    album_type: str | None
    genres: frozenset[str]


@dataclass(frozen=True, slots=True)
class CatalogTrack:
    """Metadata that does not contain service credentials or stream addresses."""

    key: TrackKey
    title: str
    artists: tuple[CatalogArtist, ...]
    album: CatalogAlbum | None
    duration: int | None
    available: bool | None
    isrc: str | None
    disc_number: int
    track_number: int
    explicit: bool | None
    genres: frozenset[str]


def parse_artwork(value: object) -> str | None:
    """Accept only the same public artwork URLs used by catalogue models."""
    return _picture(value)


def parse_tracks(payload: object) -> list[CatalogTrack]:
    """Decode the track list of a search or track detail response."""
    return _parse_list(_records(payload, "tracks"), _parse_track)


def parse_albums(payload: object) -> list[CatalogAlbum]:
    """Decode the album search results."""
    return _parse_list(_records(payload, "albums"), _parse_album)


def parse_artists(payload: object) -> list[CatalogArtist]:
    """Decode the artist search results."""
    return _parse_list(_records(payload, "artists"), _parse_artist)


def parse_track_detail(payload: object, key: TrackKey) -> CatalogTrack | None:
    """Return only the requested copy; reject a different copy in its place."""
    rows = [_object(row) for row in _records(payload, "tracks")]
    if any(_identity(row) != key for row in rows):
        raise CatalogError("Track detail identity does not match the requested catalogue copy")
    if all(_removed(row) for row in rows):
        return None
    if any(_removed(row) for row in rows):
        raise CatalogError("Conflicting track detail records")
    return _parse_list(rows, _parse_track)[0]


def parse_album_detail(payload: object, key: TrackKey) -> CatalogAlbum | None:
    """Validate the album identity without assuming its track list is complete."""
    row = _detail_record(payload, "album", key)
    return _parse_album(row) if row is not None else None


def parse_artist_detail(payload: object, key: TrackKey) -> CatalogArtist | None:
    """Validate the artist identity without using the unverified discography pages."""
    row = _detail_record(payload, "artist", key)
    return _parse_artist(row) if row is not None else None


def parse_album_tracks(payload: object, album: CatalogAlbum) -> list[CatalogTrack]:
    """Validate each row before deduplication and order the tracks by disc and position."""

    def member(record: object) -> CatalogTrack:
        row = _object(record)
        source = _identity(row).source
        if source != album.key.source or _identity(_object(row.get("album")), source) != album.key:
            raise CatalogError("Track does not belong to the requested album copy")
        return _parse_track(row, album=album)

    tracks = _parse_list(_records(payload, "tracks"), member)
    return sorted(
        tracks,
        key=lambda track: (track.disc_number or 1, not track.track_number, track.track_number),
    )


def parse_artist_tracks(payload: object, key: TrackKey) -> list[CatalogTrack]:
    """Use the artist endpoint's ranking, rejecting tracks from another source."""

    def ranked(record: object) -> CatalogTrack:
        track = _parse_track(record)
        if track.key.source != key.source:
            raise CatalogError("Artist track source does not match the requested artist copy")
        return track

    return _parse_list(_records(payload, "tracks"), ranked)


def _detail_record(payload: object, field: str, key: TrackKey) -> dict[str, object] | None:
    envelope = _object(payload)
    if field not in envelope or envelope.get("error"):
        raise CatalogError("Invalid detail response")
    if envelope[field] is None:
        return None
    row = _object(envelope[field])
    if _identity(row) != key:
        raise CatalogError("Detail identity does not match the requested catalogue copy")
    return None if _removed(row) else row


def _removed(row: dict[str, object]) -> bool:
    return row.get("deleted") is True or row.get("available") is False


def _parse_list[T: (CatalogArtist, CatalogAlbum, CatalogTrack)](
    records: Iterable[object], parse: Callable[[object], T]
) -> list[T]:
    unique: dict[TrackKey, T] = {}
    for record in records:
        item = parse(record)
        unique.setdefault(item.key, item)
    return list(unique.values())


def _parse_artist(record: object, *, source: str | None = None) -> CatalogArtist:
    row = _object(record)
    return CatalogArtist(
        key=_identity(row, source),
        name=_required_text(row.get("name"), "artist name"),
        picture=_picture(row.get("picture")),
    )


def _artist_credits(value: object, source: str) -> tuple[CatalogArtist, ...]:
    rows = (_object(row) for row in _array(value, "artists"))
    # A name alone is not an API identity; do not make a lookup ID out of it.
    return tuple(
        _parse_list(
            (row for row in rows if row.get("id") is not None),
            lambda row: _parse_artist(row, source=source),
        )
    )


def _parse_album(record: object, *, source: str | None = None) -> CatalogAlbum:
    row = _object(record)
    key = _identity(row, source)
    release = row.get("release")
    return CatalogAlbum(
        key=key,
        title=_required_text(row.get("title"), "album title"),
        artists=_artist_credits(row.get("artists", []), key.source),
        upc=_identifier(row.get("upc")),
        picture=_picture(row.get("picture")),
        explicit=_flag(row.get("explicit")),
        label=_named_value(row.get("label")),
        release=release if type(release) is int else None,
        album_type=_text(row.get("album_type")),
        genres=_genres(row.get("genre")),
    )


def _parse_track(record: object, *, album: CatalogAlbum | None = None) -> CatalogTrack:
    row = _object(record)
    key = _identity(row)
    if album is None and row.get("album") is not None:
        album_row = _object(row["album"])
        if album_row.get("id") is not None:
            album = _parse_album(album_row, source=key.source)
    return CatalogTrack(
        key=key,
        title=_required_text(row.get("title"), "title"),
        artists=_artist_credits(row.get("artists"), key.source),
        album=album,
        duration=_positive_int(row.get("duration")),
        available=_flag(row.get("streaming_available")),
        isrc=_text(row.get("isrc")),
        disc_number=_positive_int(row.get("disc_number")) or 0,
        track_number=_positive_int(row.get("track_number")) or 0,
        explicit=_flag(row.get("explicit")),
        genres=_genres(row.get("genre")),
    )


def _identity(row: dict[str, object], parent_source: str | None = None) -> TrackKey:
    item_id = _identifier(row.get("id"))
    if item_id is None:
        raise CatalogError("Missing or invalid item ID")
    source = _required_text(row.get("source", parent_source), "source")
    if any(c in source or c in item_id for c in "\r\n"):
        raise CatalogError("Invalid item identity")
    return TrackKey(source, item_id)


def _identifier(value: object) -> str | None:
    return str(value) if type(value) is int else _text(value)


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _named_value(value: object) -> str | None:
    return _text(value.get("name")) if isinstance(value, dict) else _text(value)


def _genres(value: object) -> frozenset[str]:
    values = value if isinstance(value, list) else [value]
    return frozenset(name for entry in values if (name := _named_value(entry)))


def _picture(value: object) -> str | None:
    if isinstance(value, dict):
        for size in ("medium", "normal", "big", "small", "original"):
            if address := _public_image(value.get(size)):
                return address
        return None
    return _public_image(value)


def _public_image(value: object) -> str | None:
    raw = _text(value)
    if raw is None or any(c.isspace() or not c.isprintable() or c in "#\\" for c in raw):
        return None
    if raw.startswith(("/img/", "/images/")):
        raw = f"https://lossless.am{raw}"
    try:
        address = urlsplit(raw)
        host = address.hostname or ""
        path = unquote(address.path)
        if address.netloc != host or not _IMAGE_HOST.fullmatch(host) or address.scheme != "https":
            return None
    except ValueError:
        return None
    if (
        host.endswith((".localhost", ".local", ".internal", ".lan"))
        or any(not c.isprintable() or c in "?#\\%:;" for c in path)
        or any(part in (".", "..") for part in path.split("/"))
        or _NON_ARTWORK.search(f"{host}{path}".lower())
    ):
        return None
    if host == "cdn-image.zvuk.com" and path == "/pic":
        public_picture = _zvuk_picture_query(address.query)
    else:
        yandex_picture = (
            host
            in {"music-avatars.music.yandex.net", "avatars.yandex.net", "avatars.mds.yandex.net"}
            and path.startswith("/get-music-content/")
            and re.fullmatch(r"[1-9]\d{0,3}x[1-9]\d{0,3}|orig", path.rsplit("/", 1)[-1])
        )
        public_picture = not address.query and bool(_IMAGE_PATH.search(path) or yandex_picture)
    return raw if public_picture else None


def _zvuk_picture_query(query: str) -> bool:
    """Accept only the observed public image-CDN parameters, never an arbitrary URL query."""
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)
    except ValueError:
        return False
    values = dict(pairs)
    return (
        len(pairs) == 4
        and values.keys() == {"id", "type", "size", "hash"}
        and bool(re.fullmatch(r"\d{1,32}", values["id"]))
        and values["type"] in {"release", "artist", "playlist", "track"}
        and bool(re.fullmatch(r"[1-9]\d{0,3}(?:x[1-9]\d{0,3})?", values["size"]))
        and bool(re.fullmatch(r"[A-Za-z0-9._-]{1,256}", values["hash"]))
    )


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise CatalogError("Expected a JSON object")
    return cast("dict[str, object]", value)


def _array(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise CatalogError(f"Expected a {field} array")
    return value


def _records(payload: object, field: str) -> list[object]:
    envelope = _object(payload)
    if envelope.get("error"):
        raise CatalogError(f"Invalid {field} response; expected a {field} array")
    return _array(envelope.get(field), field)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _required_text(value: object, field: str) -> str:
    text = _text(value)
    if text is None:
        raise CatalogError(f"Missing or invalid {field}")
    return text
