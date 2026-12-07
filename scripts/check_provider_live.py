"""Bounded live check of the actual provider and Music Assistant's audio decoder."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from pathlib import Path
from unittest.mock import patch

from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat, Track

from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.models.music_provider import MusicProvider
from music_assistant.testing import full_mass_context
from subscription_music_dev.provider import decode_key, encode_key


async def decode(provider: MusicProvider, offset: int) -> int:
    """Decode one second in memory; no music file or signed URL is saved."""
    details = await provider.get_stream_details(encode_key("main", "44625560"), MediaType.TRACK)
    if not isinstance(details.path, str):
        raise TypeError("No stream path")
    args = list(details.extra_input_args)
    if offset:
        args.extend(["-ss", str(offset)])
    output = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
    )
    count = 0
    iterator = get_ffmpeg_stream(
        audio_input=details.path,
        input_format=details.audio_format,
        output_format=output,
        extra_input_args=args,
        extra_output_args=["-t", "1"],
    )
    try:
        async for chunk in iterator:
            count += len(chunk)
    finally:
        await iterator.aclose()
    print(
        json.dumps(
            {
                "offset_seconds": offset,
                "decoded_PCM_bytes": count,
                "transport": details.audio_format.content_type.value,
                "codec": details.audio_format.codec_type.value,
                "rate": details.audio_format.sample_rate,
                "bits": details.audio_format.bit_depth,
            }
        ),
        flush=True,
    )
    if count != 176400:
        raise ValueError("Unexpected decoded PCM length")
    return count


async def run() -> None:
    """Load the actual external source in an isolated real MA server and decode audio."""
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
            config = await mass.config._create_provider_instance(  # noqa: SLF001 - integration harness
                "subscription_music_dev", {}, setup_data=setup
            )
            provider = mass.get_provider(config.instance_id)
            if (
                not isinstance(provider, MusicProvider)
                or provider.domain != "subscription_music_dev"
                or not provider.available
            ):
                raise TypeError("External provider did not load")
            found = await provider.search("Дима Билан Молния", [MediaType.TRACK], 5)
            assert found.tracks
            for track in found.tracks:
                assert isinstance(track, Track)
                assert decode_key(track.item_id).source
                assert all(mapping.url is None for mapping in track.provider_mappings)
            print(
                json.dumps(
                    {
                        "actual_MA_provider_loaded": True,
                        "provider_search_tracks": len(found.tracks),
                        "stream_URLs_in_catalogue": False,
                    }
                ),
                flush=True,
            )
            await decode(provider, 0)
            await asyncio.sleep(1)
            await decode(provider, 30)
    print("PROVIDER_LIVE_CHECK_PASSED", flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(asyncio.wait_for(run(), 75))
    except Exception as error:  # noqa: BLE001 - never print service bodies, tokens or signed URLs
        print(
            "PROVIDER_LIVE_CHECK_FAILED",
            type(error).__name__,
            "status",
            getattr(error, "status", None),
            flush=True,
        )
        import traceback

        print(
            "FAILURE_FRAMES",
            [
                (frame.name, frame.lineno, frame.filename.rsplit("/", 2)[-1])
                for frame in traceback.extract_tb(error.__traceback__)
            ],
            flush=True,
        )
        raise SystemExit(1) from None
