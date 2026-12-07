"""Regress mutable native-quality URLs without retaining finished streams. Author: Delliaf."""

import gc
from typing import Any
from weakref import ref

from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.queue_item import QueueItem

from subscription_music_dev.provider import encode_key
from tests.test_lossless_provider import provider, row

# ruff: noqa: SLF001 - exercise provider-owned cache references and unload boundaries


def _configured_provider() -> Any:
    instance = provider()
    instance._client.get_track.return_value = {"tracks": [row()]}
    instance._client.stream_details.return_value = (
        "https://lossless.am/api/stream/track?_token=fixture-only",
        {"Content-Type": "audio/mp4", "X-Track-Container": "flac"},
    )
    return instance


async def test_unload_expires_queued_details_before_device_preference_can_change() -> None:
    """A queued codec must not survive a reload that reuses the mutable device URL."""
    instance = _configured_provider()
    identity = encode_key("main", "0042")
    first = await instance.get_stream_details(identity, MediaType.TRACK)
    second = await instance.get_stream_details(identity, MediaType.TRACK)
    queue = QueueItem.from_media_item("fixture-queue", await instance.get_track(identity))
    queue.streamdetails = first
    assert first.expiration == 60
    await instance.unload()
    assert queue.streamdetails.expiration == 0
    assert second.expiration == 0
    assert first.audio_format.codec_type == ContentType.FLAC
    assert first.path is not None


async def test_issued_details_are_weak_and_isolated_between_provider_instances() -> None:
    """Tracking must neither leak tokens/audio descriptors nor invalidate another instance."""
    first, other = _configured_provider(), _configured_provider()
    identity = encode_key("main", "0042")
    details = await first.get_stream_details(identity, MediaType.TRACK)
    other_details = await other.get_stream_details(identity, MediaType.TRACK)
    weak = ref(details)
    del details
    gc.collect()
    assert weak() is None
    assert not first._issued_details
    await first.unload()
    assert other_details.expiration == 60
    await other.unload()
    assert other_details.expiration == 0
