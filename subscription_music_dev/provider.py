"""Authenticated Lossless.am catalogue and HTTP streaming."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from typing import Any, NoReturn, override
from uuid import RFC_4122, UUID, uuid5
from weakref import WeakValueDictionary

import aiohttp
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
    ContentType,
    ExternalID,
    ImageType,
    MediaType,
    StreamType,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Playlist,
    ProviderMapping,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider

from .auth_session import AuthSession
from .client import LosslessClient, LosslessError, NativeQuality
from .credentials import Credentials, load_credentials, parse_session_bundle
from .library import LibraryError, parse_owned_playlists, unwrap_saved
from .lossless_catalog import (
    CatalogAlbum,
    CatalogArtist,
    CatalogError,
    CatalogTrack,
    TrackKey,
    parse_album_detail,
    parse_album_tracks,
    parse_albums,
    parse_artist_detail,
    parse_artist_tracks,
    parse_artists,
    parse_artwork,
    parse_track_detail,
    parse_tracks,
)
from .lossless_stream import parse_stream_format
from .source_search import SourceMode, SourceRecoveryError, SourceSearch, SourceSearchError

CONF_SESSION_FILE = "session_file"
CONF_CLIENT_FILE = "client_config_file"
CONF_SESSION_JSON = "session_json"
CONF_USER_AGENT = "user_agent"
CONF_DEVICE_ID = "native_device_id"
CONF_NATIVE_QUALITY = "native_quality"
CONF_SOURCE_MODE = "source_mode"
_DEVICE_NAMESPACE = UUID("c17480f1-c554-4d10-8567-a65e7f703231")
_ALBUM_TYPES = {album_type.value: album_type for album_type in AlbumType}
_ACCOUNT_SOURCE = "account"


def encode_key(source: str, item_id: str) -> str:
    """Preserve both source namespace and exact ID, including leading zeroes."""
    return base64.urlsafe_b64encode(json.dumps([source, item_id]).encode()).decode().rstrip("=")


def decode_key(value: str) -> TrackKey:
    """Reject malformed identities instead of selecting another catalogue copy."""
    if not value or len(value) > 2048:
        raise MediaNotFoundError("Invalid Lossless.am item identity")
    try:
        parts = json.loads(
            base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        )
    except ValueError, binascii.Error, UnicodeError:
        raise MediaNotFoundError("Invalid Lossless.am item identity") from None
    if (
        not isinstance(parts, list)
        or len(parts) != 2
        or not all(isinstance(p, str) and p.strip() for p in parts)
    ):
        raise MediaNotFoundError("Invalid Lossless.am item identity")
    return TrackKey(parts[0], parts[1])


def _validate_search_catalogue(payload: object) -> None:
    parse_tracks(payload)
    parse_albums(payload)
    parse_artists(payload)


class LosslessMusicProvider(MusicProvider):
    """Stream exact copies and temporarily select an authorized search catalogue."""

    _client: LosslessClient
    _user_agent: str
    _http: aiohttp.ClientSession | None = None
    _device_id: UUID | None = None
    _source_mode = SourceMode.BOTH
    _issued_details: WeakValueDictionary[int, StreamDetails] | None = None

    @override
    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Offer native device quality and catalogue search options."""
        return (
            ConfigEntry(
                key=CONF_NATIVE_QUALITY,
                type=ConfigEntryType.STRING,
                label="Native streaming quality",
                description=(
                    "Applies only to this Music Assistant device on Lossless.am. "
                    "Maximum available is the service's legacy mqa preference, not an MQA "
                    "codec setting. The service determines the actual format and bitrate for each track."
                ),
                default_value=NativeQuality.MAXIMUM.value,
                options=[
                    ConfigValueOption(NativeQuality.MAXIMUM.value, "Maximum available"),
                    ConfigValueOption(NativeQuality.LOSSLESS.value, "Lossless (CD preference)"),
                    ConfigValueOption(NativeQuality.MP3.value, "MP3"),
                ],
            ),
            ConfigEntry(
                key=CONF_SOURCE_MODE,
                type=ConfigEntryType.STRING,
                label="Search sources",
                description=(
                    "Search can temporarily switch the account-wide source preference, including "
                    "on the website. The provider verifies restoration before returning results. "
                    "This option does not change the source of tracks already selected for playback."
                ),
                default_value=SourceMode.BOTH.value,
                options=[
                    ConfigValueOption(SourceMode.BOTH.value, "Both sources"),
                    ConfigValueOption(SourceMode.MAIN.value, "Яндекс"),
                    ConfigValueOption(SourceMode.ALT2.value, "Звук"),
                ],
            ),
        )

    def _configured_source_mode(self) -> SourceMode:
        value: object = None
        with suppress(KeyError):
            value = self.config.get_value(CONF_SOURCE_MODE)
        if value is None:
            return SourceMode.BOTH
        if isinstance(value, str):
            with suppress(ValueError):
                return SourceMode(value)
        raise LoginFailed("Invalid Lossless.am search source mode")

    def _native_quality(self) -> NativeQuality:
        value: object = None
        with suppress(KeyError):
            value = self.config.get_value(CONF_NATIVE_QUALITY)
        if value is None:
            return NativeQuality.MAXIMUM
        if isinstance(value, str):
            with suppress(ValueError):
                return NativeQuality(value)
        raise LoginFailed("Invalid Lossless.am native quality; choose maximum, lossless or MP3")

    def _native_device_id(self) -> UUID:
        saved = self.get_setup_value(CONF_DEVICE_ID)
        if isinstance(saved, str):
            with suppress(ValueError):
                parsed = UUID(saved)
                if saved == str(parsed) and parsed.variant == RFC_4122 and parsed.version == 4:
                    return parsed
        if saved is not None:
            raise LoginFailed("Invalid stored Lossless.am device ID")

        # A single-instance provider may have the same instance ID on different servers.
        server_id: object = getattr(self.mass, "server_id", None)
        instance_id = self.instance_id
        if not isinstance(server_id, str) or not server_id.strip() or not instance_id.strip():
            raise LoginFailed("Missing stable Music Assistant identity for the Lossless.am device")
        return uuid5(_DEVICE_NAMESPACE, json.dumps([server_id, instance_id], separators=(",", ":")))

    async def handle_async_init(self) -> None:
        """Validate login, then register and verify the instance's native stream preference."""
        quality = self._native_quality()
        self._source_mode = self._configured_source_mode()
        device_id = self._native_device_id()
        try:
            credentials, auth_session = await self._load_auth()
        except OSError, ValueError, TypeError:
            raise LoginFailed("Invalid Lossless.am session or private session storage") from None
        self._user_agent = credentials.user_agent
        self._http = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        self._client = LosslessClient(
            self._http,
            access_token=credentials.access_token,
            user_agent=credentials.user_agent,
            has_session=credentials.has_session,
            auth_session=auth_session,
        )
        try:
            account_id = await self._client.validate()
            directory = Path(self.mass.storage_path) / f"{self.domain}-source-state"
            await self._client.enable_source_search(
                SourceSearch(
                    self._client,
                    directory,
                    account_id,
                    device_id,
                    validate=_validate_search_catalogue,
                )
            )
            await self._client.configure_device(device_id, quality)
        except BaseException as error:
            await self._close_http()
            if isinstance(error, LosslessError):
                self._raise_service_error(error)
            if isinstance(error, SourceSearchError):
                self._raise_source_error(error)
            raise
        self._device_id = device_id

    async def _load_auth(self) -> tuple[Credentials, AuthSession | None]:
        bundle = self.get_setup_value(CONF_SESSION_JSON)
        storage = Path(self.mass.storage_path)
        if bundle is not None:
            credentials = parse_session_bundle(bundle, self.get_setup_value(CONF_USER_AGENT))
            if credentials.refresh_token is None:
                return credentials, None
            server_id: object = getattr(self.mass, "server_id", None)
            if not isinstance(server_id, str):
                raise ValueError("Missing Music Assistant server identity")
            return credentials, await AuthSession.open_imported(
                storage,
                credentials,
                server_id=server_id,
                instance_id=self.instance_id,
            )

        session_path = self.get_setup_value(CONF_SESSION_FILE)
        client_path = self.get_setup_value(CONF_CLIENT_FILE)
        if (
            not isinstance(session_path, str)
            or not session_path
            or not isinstance(client_path, str)
            or not client_path
        ):
            raise LoginFailed("Import a Lossless.am session JSON in the provider setup")
        credentials = await asyncio.to_thread(load_credentials, session_path, client_path)
        if credentials.refresh_token is None:
            return credentials, None
        return credentials, await AuthSession.open(storage, session_path, credentials)

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """Remove a verified device only on provider removal; always close the session."""
        # Native quality is mutable behind the same device URL. Expire every
        # queued descriptor before a new instance changes that device preference.
        if self._issued_details is not None:
            for details in tuple(self._issued_details.values()):
                details.expiration = 0
            self._issued_details.clear()
        device_id, self._device_id = self._device_id, None
        try:
            if self._http is not None:
                await self._client.drain()
                if is_removed and device_id is not None:
                    await self._client.remove_device(device_id)
        except LosslessError as error:
            self._raise_service_error(error)
        finally:
            await self._close_http()

    async def _close_http(self) -> None:
        http, self._http = self._http, None
        if http is not None:
            await http.close()

    @property
    def is_streaming_provider(self) -> bool:
        """The catalogue is larger than the user's library."""
        return True

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Advertise the catalogue types with search and exact detail lookups."""
        return {MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST, MediaType.PLAYLIST}

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Search requested types with a per-type limit after exact deduplication."""
        result = SearchResults()
        requested = {MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST}.intersection(media_types)
        if not requested or limit <= 0 or not search_query.strip():
            return result
        with self._catalogue_errors():
            payload = await self._client.search(search_query, self._source_mode)
            if MediaType.TRACK in requested:
                result.tracks = [self._track(row) for row in parse_tracks(payload)[:limit]]
            if MediaType.ALBUM in requested:
                result.albums = [self._album(row) for row in parse_albums(payload)[:limit]]
            if MediaType.ARTIST in requested:
                result.artists = [self._artist(row) for row in parse_artists(payload)[:limit]]
        return result

    @override
    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Describe real discovery rows without fetching live service metadata."""
        rows = (
            ("new", "Новинки", "mdi:new-box", True),
            ("popular", "Популярное", "mdi:trending-up", True),
            ("playlists", "Мои плейлисты", "mdi:playlist-music", False),
        )
        return [
            RecommendationFolder(
                item_id=item_id,
                provider=self.instance_id,
                name=name,
                icon=icon,
                path=f"{self.instance_id}://recommendations/{item_id}",
                is_playable=playable,
            )
            for item_id, name, icon, playable in rows
        ]

    @override
    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """Fetch one real ranked section or the current personal playlist collection."""
        if item_id == "playlists":
            return UniqueList([item async for item in self.get_library_playlists()])
        if item_id not in {"new", "popular"}:
            raise MediaNotFoundError("Unknown Lossless.am discovery section")
        with self._catalogue_errors():
            payload = await self._client.get_discovery(item_id)
            metadata = payload.get("playlist")
            if payload.get("error") or not isinstance(metadata, dict):
                raise LibraryError("Invalid Lossless.am discovery metadata")
            source = metadata.get("source")
            if not isinstance(source, str):
                raise LibraryError("Invalid Lossless.am discovery source")
            self._playlist(metadata, source)
            tracks = parse_tracks(payload)
            if any(row.key.source != source for row in tracks):
                raise LibraryError("Lossless.am discovery track source changed")
            return UniqueList([self._track(row) for row in tracks])

    @override
    async def sync_library(self, media_type: MediaType) -> None:
        """Refresh remote collection snapshots before MA imports the selected category."""
        self._client.invalidate_collection_cache()
        await super().sync_library(media_type)

    @override
    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Yield the saved account artists, never artists from arbitrary search results."""
        with self._catalogue_errors():
            rows = unwrap_saved(await self._client.get_library(), "artists")
            items = [self._artist(row) for row in parse_artists({"artists": rows})]
        for item in items:
            yield item

    @override
    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Yield complete saved releases from the account library."""
        with self._catalogue_errors():
            rows = unwrap_saved(await self._client.get_library(), "albums")
            items = [self._album(row) for row in parse_albums({"albums": rows})]
        for item in items:
            yield item

    @override
    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield saved tracks with exact source identities and no per-track requests."""
        with self._catalogue_errors():
            rows = unwrap_saved(await self._client.get_liked_tracks(), "tracks")
            items = [self._track(row) for row in parse_tracks({"tracks": rows})]
        for item in items:
            yield item

    @override
    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Include saved catalogue playlists, owned playlists and the real liked collection."""
        with self._catalogue_errors():
            payload = await self._client.get_library()
            rows = unwrap_saved(payload, "playlists")
            items = [self._playlist(row, row["source"]) for row in rows]
            owned = parse_owned_playlists(payload)
            items.extend(self._playlist(row, _ACCOUNT_SOURCE) for row in owned)
            items.append(self._liked_playlist())
        seen: set[str] = set()
        for item in items:
            if item.item_id not in seen:
                seen.add(item.item_id)
                yield item

    def _liked_playlist(self) -> Playlist:
        return self._playlist({"id": "liked", "title": "Liked tracks"}, _ACCOUNT_SOURCE)

    def _playlist(self, value: object, source: str) -> Playlist:
        if not isinstance(value, dict) or source not in {"main", "alt2", _ACCOUNT_SOURCE}:
            raise LibraryError("Invalid Lossless.am playlist metadata")
        item_id, title = value.get("id"), value.get("title")
        if (
            type(item_id) not in (str, int)
            or not str(item_id).strip()
            or not isinstance(title, str)
            or not title.strip()
            or (source != _ACCOUNT_SOURCE and value.get("source") != source)
        ):
            raise LibraryError("Invalid Lossless.am playlist identity")
        mapping = self._mapping(TrackKey(source, str(item_id)))
        item = Playlist(
            item_id=mapping.item_id,
            provider=self.instance_id,
            name=title,
            provider_mappings={mapping},
            owner="Lossless.am",
            is_editable=False,
            supported_mediatypes={MediaType.TRACK},
        )
        if picture := parse_artwork(value.get("picture")):
            item.metadata.add_image(self._image(picture))
        return item

    async def _playlist_detail(self, key: TrackKey) -> dict[str, Any]:
        if key.source == _ACCOUNT_SOURCE:
            return await self._client.get_user_playlist(key.item_id)
        if key.source in {"main", "alt2"}:
            return await self._client.get_catalog_playlist(key.source, key.item_id)
        raise MediaNotFoundError("Unknown Lossless.am playlist source")

    @override
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Resolve one owned or source-specific playlist without substituting a copy."""
        key = decode_key(prov_playlist_id)
        if key == TrackKey(_ACCOUNT_SOURCE, "liked"):
            return self._liked_playlist()
        with self._catalogue_errors():
            payload = await self._playlist_detail(key)
            if payload.get("error"):
                raise LibraryError("Invalid Lossless.am playlist response")
            item = self._playlist(payload.get("playlist"), key.source)
            if item.item_id != prov_playlist_id:
                raise LibraryError("Lossless.am playlist identity changed")
            return item

    @override
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return the complete observed unpaged response once, preserving repeated tracks."""
        if page < 0:
            raise MediaNotFoundError("Invalid Lossless.am playlist page")
        if page:
            return []
        key = decode_key(prov_playlist_id)
        with self._catalogue_errors():
            if key == TrackKey(_ACCOUNT_SOURCE, "liked"):
                rows = unwrap_saved(await self._client.get_liked_tracks(), "tracks")
            else:
                payload = await self._playlist_detail(key)
                item = self._playlist(payload.get("playlist"), key.source)
                if item.item_id != prov_playlist_id:
                    raise LibraryError("Lossless.am playlist identity changed")
                if key.source == _ACCOUNT_SOURCE:
                    rows = unwrap_saved(payload, "tracks")
                else:
                    raw_rows = payload.get("tracks")
                    if payload.get("error") or not isinstance(raw_rows, list):
                        raise LibraryError("Invalid Lossless.am playlist track list")
                    rows = raw_rows
            tracks = []
            for position, row in enumerate(rows, 1):
                track = self._track(parse_tracks({"tracks": [row]})[0])
                if key.source != _ACCOUNT_SOURCE and decode_key(track.item_id).source != key.source:
                    raise LibraryError("Lossless.am playlist track source changed")
                track.position = position
                tracks.append(track)
            return tracks

    async def get_track(self, prov_track_id: str) -> Track:
        """Resolve exactly the requested namespace and recording ID."""
        track, _ = await self._detail(prov_track_id, self._client.get_track, parse_track_detail)
        return self._track(track)

    async def get_album(self, prov_album_id: str) -> Album:
        """Resolve the requested release without fetching additional items."""
        album, _ = await self._detail(prov_album_id, self._client.get_album, parse_album_detail)
        return self._album(album)

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Return validated tracks from the requested release in disc and track order."""
        album, payload = await self._detail(
            prov_album_id, self._client.get_album, parse_album_detail
        )
        with self._catalogue_errors():
            tracks = parse_album_tracks(payload, album)
        return [self._track(track) for track in tracks]

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Resolve the requested artist from its source-specific detail response."""
        artist, _ = await self._detail(prov_artist_id, self._client.get_artist, parse_artist_detail)
        return self._artist(artist)

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Return the ranked tracks supplied with the artist, without paging discography."""
        artist, payload = await self._detail(
            prov_artist_id, self._client.get_artist, parse_artist_detail
        )
        with self._catalogue_errors():
            tracks = parse_artist_tracks(payload, artist.key)
        return [self._track(track) for track in tracks]

    async def _detail[T](
        self,
        item_id: str,
        request: Callable[[str, str], Awaitable[dict[str, Any]]],
        parse: Callable[[object, TrackKey], T | None],
    ) -> tuple[T, dict[str, Any]]:
        key = decode_key(item_id)
        with self._catalogue_errors():
            payload = await request(key.source, key.item_id)
            item = parse(payload, key)
        if item is None:
            raise MediaNotFoundError("Item not found in the selected Lossless.am source")
        return item, payload

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Resolve a fresh server-side stream address and observed transport format."""
        if media_type != MediaType.TRACK:
            raise MediaNotFoundError("This source currently streams tracks only")
        key = decode_key(item_id)
        device_id = self._device_id
        if device_id is None:
            raise ResourceTemporarilyUnavailable("Lossless.am streaming device is not configured")
        track = await self.get_track(item_id)
        if not any(mapping.available for mapping in track.provider_mappings):
            raise MediaNotFoundError("This catalogue copy is unavailable")
        try:
            url, headers = await self._client.stream_details(
                key.source, key.item_id, device_id=device_id
            )
        except LosslessError as error:
            self._raise_service_error(error)
        fmt = parse_stream_format(headers)
        transport = {
            "audio/mp4": ContentType.MP4,
            "audio/flac": ContentType.FLAC,
            "audio/x-flac": ContentType.FLAC,
            "audio/mpeg": ContentType.MP3,
            "audio/aac": ContentType.AAC,
            "audio/ogg": ContentType.OGG,
        }.get(fmt.content_type or "", ContentType.UNKNOWN)
        codec = ContentType.try_parse(fmt.service_format or "?")
        if codec == ContentType.UNKNOWN and transport in (ContentType.MP3, ContentType.FLAC):
            codec = transport
        audio = AudioFormat(content_type=transport, codec_type=codec)
        if fmt.sample_rate_hz:
            audio.sample_rate = fmt.sample_rate_hz
        if fmt.bit_depth:
            audio.bit_depth = fmt.bit_depth
        if fmt.channels:
            audio.channels = fmt.channels
        if fmt.bitrate_bps:
            audio.bit_rate = fmt.bitrate_bps // 1000
        details = StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=audio,
            media_type=MediaType.TRACK,
            stream_type=StreamType.HTTP,
            path=url,
            duration=track.duration or None,
            allow_seek=True,
            can_seek=any(k.lower() == "content-range" for k in headers),
            extra_input_args=["-user_agent", self._user_agent],
            expiration=60,
        )
        return self._remember_stream_details(details)

    def _remember_stream_details(self, details: StreamDetails) -> StreamDetails:
        """Keep only weak references so a reload can expire outstanding queue metadata."""
        if self._issued_details is None:
            self._issued_details = WeakValueDictionary()
        self._issued_details[id(details)] = details
        return details

    def _track(self, row: CatalogTrack) -> Track:
        """Build metadata without including service preview or streaming URLs."""
        mapping = self._mapping(row.key, available=row.available is not False)
        track = Track(
            item_id=mapping.item_id,
            provider=self.instance_id,
            name=row.title,
            duration=row.duration or 0,
            disc_number=row.disc_number,
            track_number=row.track_number,
            album=self._album(row.album) if row.album is not None else None,
            provider_mappings={mapping},
        )
        for artist in row.artists:
            track.artists.append(self._artist(artist))
        if row.isrc:
            track.external_ids.add((ExternalID.ISRC, row.isrc))
        if row.explicit is not None:
            track.metadata.explicit = row.explicit
        if row.genres:
            track.metadata.genres = set(row.genres)
        if row.album is not None and row.album.picture:
            track.metadata.add_image(self._image(row.album.picture))
        return track

    def _artist(self, row: CatalogArtist) -> Artist:
        mapping = self._mapping(row.key)
        artist = Artist(
            item_id=mapping.item_id,
            provider=self.instance_id,
            name=row.name,
            provider_mappings={mapping},
        )
        if row.picture:
            artist.metadata.add_image(self._image(row.picture))
        return artist

    def _album(self, row: CatalogAlbum) -> Album:
        mapping = self._mapping(row.key)
        album = Album(
            item_id=mapping.item_id,
            provider=self.instance_id,
            name=row.title,
            provider_mappings={mapping},
        )
        for artist in row.artists:
            album.artists.append(self._artist(artist))
        if row.upc:
            album.external_ids.add((ExternalID.BARCODE, row.upc))
        if row.release is not None:
            with suppress(ValueError, OverflowError, OSError):
                album.year = datetime.fromtimestamp(row.release, tz=UTC).year
        if row.album_type and (album_type := _ALBUM_TYPES.get(row.album_type.lower())):
            album.album_type = album_type
        if row.explicit is not None:
            album.metadata.explicit = row.explicit
        if row.label:
            album.metadata.label = row.label
        if row.genres:
            album.metadata.genres = set(row.genres)
        if row.picture:
            album.metadata.add_image(self._image(row.picture))
        return album

    def _mapping(self, key: TrackKey, *, available: bool = True) -> ProviderMapping:
        return ProviderMapping(
            item_id=encode_key(key.source, key.item_id),
            provider_domain=self.domain,
            provider_instance=self.instance_id,
            available=available,
            audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
        )

    def _image(self, address: str) -> MediaItemImage:
        return MediaItemImage(
            type=ImageType.THUMB,
            path=address,
            provider=self.instance_id,
            remotely_accessible=True,
        )

    @contextmanager
    def _catalogue_errors(self) -> Iterator[None]:
        try:
            yield
        except LosslessError as error:
            self._raise_service_error(error)
        except SourceSearchError as error:
            self._raise_source_error(error)
        except CatalogError, LibraryError:
            raise ResourceTemporarilyUnavailable(
                "Lossless.am returned invalid catalogue metadata"
            ) from None

    @staticmethod
    def _raise_source_error(error: SourceSearchError) -> NoReturn:
        if isinstance(error, SourceRecoveryError):
            cause = error.cause
            delay = cause.retry_after if isinstance(cause, LosslessError) else None
            raise ResourceTemporarilyUnavailable(
                "Could not restore the Lossless.am account search preference; recovery is pending",
                backoff_time=ceil(delay or 0),
            ) from None
        raise ResourceTemporarilyUnavailable(str(error)) from None

    @staticmethod
    def _raise_service_error(error: LosslessError) -> NoReturn:
        """Translate status data, never private addresses or service response bodies."""
        if error.status in (401, 403):
            raise LoginFailed(
                "Lossless.am session rejected; replace credentials and reconfigure"
            ) from None
        if error.status in (404, 410):
            raise MediaNotFoundError("Lossless.am item not found") from None
        raise ResourceTemporarilyUnavailable(
            "Lossless.am request unavailable", backoff_time=ceil(error.retry_after or 0)
        ) from None
