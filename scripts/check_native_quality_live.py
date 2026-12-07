"""Bounded real MA native-quality/reload check; audio stays in memory. Author: Delliaf."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem

from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.models.music_provider import MusicProvider
from music_assistant.testing import full_mass_context
from subscription_music_dev.provider import encode_key

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails

# ruff: noqa: SLF001 - exercise the pinned template's real provider-loading fixture


async def decode(details: StreamDetails, offset: int) -> int:
    """Use MA's decoder without keeping an audio file."""
    args = list(details.extra_input_args)
    assert isinstance(details.path, str)
    if offset:
        args.extend(["-ss", str(offset)])
    stream = get_ffmpeg_stream(
        audio_input=details.path,
        input_format=details.audio_format,
        output_format=AudioFormat(
            content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
        ),
        extra_input_args=args,
        extra_output_args=["-t", "1"],
    )
    count = 0
    try:
        async for chunk in stream:
            count += len(chunk)
    finally:
        await stream.aclose()
    assert count == 176400
    return count


async def run() -> None:
    """Change native quality through real MA config updates and verify decoded output."""
    setup = {
        "session_file": "/auth/lossless-session.json",
        "client_config_file": "/auth/client.json",
        "native_device_id": str(uuid4()),
    }
    stale_queue = False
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
            queue_item = None
            try:
                for index, quality in enumerate(("mqa", "mp3", "flac", "mqa")):
                    if quality != "mqa" or queue_item is not None:
                        old = provider
                        await mass.config.save_provider_config(
                            "subscription_music_dev",
                            {"native_quality": quality},
                            instance_id=config.instance_id,
                        )
                        for _ in range(60):
                            candidate = mass.get_provider(config.instance_id)
                            if (
                                isinstance(candidate, MusicProvider)
                                and candidate is not old
                                and candidate.available
                            ):
                                provider = candidate
                                break
                            await asyncio.sleep(0.2)
                        else:
                            raise RuntimeError("Provider did not reload")
                    details = await provider.get_stream_details(
                        encode_key("main", "44625560"), MediaType.TRACK
                    )
                    expected = ContentType.MP3 if quality == "mp3" else ContentType.FLAC
                    assert details.audio_format.codec_type == expected
                    if queue_item is None:
                        track = await provider.get_track(encode_key("main", "44625560"))
                        queue_item = QueueItem.from_media_item("lossless-quality-probe", track)
                        queue_item.streamdetails = details
                    elif quality == "mp3":
                        cached = await mass.streams.audio.get_stream_details(queue_item)
                        stale_queue = cached.audio_format.codec_type != expected
                        print(
                            json.dumps(
                                {
                                    "queue_cached_codec": cached.audio_format.codec_type.value,
                                    "expected_after_reload": expected.value,
                                    "stale_queue_cache": stale_queue,
                                }
                            ),
                            flush=True,
                        )
                    count = await decode(details, 30 if index == 3 else 0)
                    print(
                        json.dumps(
                            {
                                "native_quality": quality,
                                "actual_codec": details.audio_format.codec_type.value,
                                "transport": details.audio_format.content_type.value,
                                "decoded_PCM_bytes": count,
                            }
                        ),
                        flush=True,
                    )
            finally:
                await provider.unload(is_removed=True)
                print("Owned integration device removal verified by provider client", flush=True)
    if stale_queue:
        raise RuntimeError("QUEUE_QUALITY_CACHE_STALE")
    print("NATIVE_QUALITY_LIVE_CHECK_PASSED", flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(asyncio.wait_for(run(), 110))
    except Exception as error:  # noqa: BLE001 - keep private transport errors out of output
        print("NATIVE_QUALITY_LIVE_CHECK_FAILED", type(error).__name__, flush=True)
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
