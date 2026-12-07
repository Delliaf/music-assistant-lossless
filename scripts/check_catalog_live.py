"""Bounded real-MA catalogue acceptance, without saved music or account mutations."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from pathlib import Path
from unittest.mock import patch

# ruff: noqa: SLF001 - exercise the pinned template's real provider-loading fixture
from music_assistant_models.enums import MediaType

from music_assistant.models.music_provider import MusicProvider
from music_assistant.testing import full_mass_context


async def run() -> None:
    """Verify real search, source identity, artist and album detail lookups."""
    setup = {
        "session_file": "/auth/lossless-session.json",
        "client_config_file": "/auth/client.json",
    }
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch(
            "music_assistant.controllers.community_catalog.controller.CommunityCatalogController._needs_index",
            return_value=False,
        ),
    ):
        async with full_mass_context(Path(tmp), dev_providers_path=Path("/work")) as mass:
            config = await mass.config._create_provider_instance(
                "subscription_music_dev", {}, setup_data=setup
            )
            provider = mass.get_provider(config.instance_id)
            assert isinstance(provider, MusicProvider)
            assert provider.available
            result = await provider.search(
                "Daft Punk Get Lucky", [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST], 3
            )
            assert result.tracks
            assert result.albums
            assert result.artists
            first_album = result.albums[0]
            album = await provider.get_album(first_album.item_id)
            assert album.item_id == first_album.item_id
            tracks = await provider.get_album_tracks(first_album.item_id)
            assert tracks
            assert all(track.album and track.album.item_id == album.item_id for track in tracks)
            first_artist = result.artists[0]
            artist = await provider.get_artist(first_artist.item_id)
            assert artist.item_id == first_artist.item_id
            top = await provider.get_artist_toptracks(first_artist.item_id)
            assert top
            assert all(any(a.item_id == artist.item_id for a in track.artists) for track in top)
            safe = json.dumps(result.to_dict(), ensure_ascii=False)
            assert "_token=" not in safe
            assert "/api/stream/" not in safe
            print(
                json.dumps(
                    {
                        "actual_MA_provider_loaded": True,
                        "search_tracks": len(result.tracks),
                        "search_albums": len(result.albums),
                        "search_artists": len(result.artists),
                        "album_tracks": len(tracks),
                        "artist_toptracks": len(top),
                        "exact_detail_roundtrips": True,
                        "stream_URLs_in_catalogue": False,
                    }
                ),
                flush=True,
            )
    print("CATALOGUE_LIVE_CHECK_PASSED", flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(asyncio.wait_for(run(), 75))
    except Exception as error:  # noqa: BLE001 - keep private transport errors out of output
        print("CATALOGUE_LIVE_CHECK_FAILED", type(error).__name__, flush=True)
        import traceback

        print(
            "FAILURE_FRAMES",
            [
                (f.name, f.lineno, f.filename.rsplit("/", 2)[-1])
                for f in traceback.extract_tb(error.__traceback__)
            ],
            flush=True,
        )
        raise SystemExit(1) from None
