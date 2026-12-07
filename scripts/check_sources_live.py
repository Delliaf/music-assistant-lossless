"""Verify real two-source search, exact copies and restoration in isolated MA. Author: Delliaf."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from uuid import uuid4

from music_assistant_models.enums import MediaType

from music_assistant.models.music_provider import MusicProvider
from music_assistant.testing import full_mass_context
from scripts.check_native_quality_live import decode
from subscription_music_dev.provider import decode_key

if TYPE_CHECKING:
    from subscription_music_dev.provider import LosslessMusicProvider

# ruff: noqa: SLF001 - bounded acceptance of the real provider against the pinned template fixture


async def run() -> None:
    """Keep recovery state on the private evidence mount even if a live check fails."""
    storage = Path("/evidence/source-live")
    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    setup = {
        "session_file": "/auth/lossless-session.json",
        "client_config_file": "/auth/client.json",
        "native_device_id": str(uuid4()),
    }
    with patch(
        "music_assistant.controllers.community_catalog.controller.CommunityCatalogController._needs_index",
        return_value=False,
    ):
        async with full_mass_context(storage, dev_providers_path=Path("/work")) as mass:
            for previous in await mass.config.get_provider_configs():
                if previous.domain == "subscription_music_dev":
                    await mass.config.remove_provider_config(previous.instance_id)
            config = await mass.config._create_provider_instance(
                "subscription_music_dev", {}, setup_data=setup
            )
            loaded = mass.get_provider(config.instance_id)
            assert isinstance(loaded, MusicProvider)
            provider = cast("LosslessMusicProvider", loaded)
            account = await provider._client.validate()
            original = await provider._client.read_search_preference(account)
            query = "Queen Bohemian Rhapsody"
            kinds = [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST]
            try:
                both = await provider.search(query, kinds, 6)
                for rows in (both.tracks, both.albums, both.artists):
                    assert rows
                    assert {decode_key(item.item_id).source for item in rows} == {"main", "alt2"}
                assert await provider._client.read_search_preference(account) == original
                cached = await provider.search(query, kinds, 6)
                assert cached.to_dict() == both.to_dict()
                first = {decode_key(item.item_id).source: item for item in both.tracks}
                for mode in ("main", "alt2"):
                    old = provider
                    await mass.config.save_provider_config(
                        "subscription_music_dev",
                        {"source_mode": mode},
                        instance_id=config.instance_id,
                    )
                    for _ in range(70):
                        candidate = mass.get_provider(config.instance_id)
                        if (
                            isinstance(candidate, MusicProvider)
                            and candidate is not old
                            and candidate.available
                        ):
                            provider = cast("LosslessMusicProvider", candidate)
                            break
                        await asyncio.sleep(0.2)
                    else:
                        raise TimeoutError("Source-mode reload did not finish")
                    single = await provider.search(query, kinds, 3)
                    for rows in (single.tracks, single.albums, single.artists):
                        assert rows
                        assert {decode_key(item.item_id).source for item in rows} == {mode}
                    assert await provider._client.read_search_preference(account) == original
                    print(
                        json.dumps(
                            {"source_mode": mode, "tracks": len(single.tracks), "restored": True}
                        ),
                        flush=True,
                    )
                for source, item in first.items():
                    track = await provider.get_track(item.item_id)
                    assert track.item_id == item.item_id
                    details = await provider.get_stream_details(item.item_id, MediaType.TRACK)
                    count = await decode(details, 0)
                    print(
                        json.dumps({"exact_playback_source": source, "PCM_bytes": count}),
                        flush=True,
                    )
                assert await provider._client.read_search_preference(account) == original
                assert not list((storage / "subscription_music_dev-source-state").glob("*.json"))
                print(
                    json.dumps(
                        {
                            "both_tracks": len(both.tracks),
                            "both_albums": len(both.albums),
                            "both_artists": len(both.artists),
                            "original_preference_restored": True,
                            "pending_recovery_records": 0,
                        }
                    ),
                    flush=True,
                )
            finally:
                await mass.config.remove_provider_config(config.instance_id)
    print("TWO_SOURCE_LIVE_CHECK_PASSED", flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(asyncio.wait_for(run(), 150))
    except Exception as error:  # noqa: BLE001 - prevent private transport addresses in diagnostic output
        print("TWO_SOURCE_LIVE_CHECK_FAILED", type(error).__name__, flush=True)
        print(
            "FAILURE_FRAMES",
            [
                (frame.name, frame.lineno, Path(frame.filename).name)
                for frame in traceback.extract_tb(error.__traceback__)
            ],
            flush=True,
        )
        raise SystemExit(1) from None
