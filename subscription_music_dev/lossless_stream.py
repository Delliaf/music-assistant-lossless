"""Read stream format observations without opening or saving audio."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True, slots=True)
class StreamFormat:
    """Keep the response MIME type separate from the service's format label."""

    content_type: str | None
    service_format: str | None
    sample_rate_hz: int | None
    bit_depth: int | None
    channels: int | None
    bitrate_bps: int | None


def parse_stream_format(headers: Mapping[str, str]) -> StreamFormat:
    """Interpret known headers only; leave missing or invalid values unknown."""
    fields = {name.lower(): value.strip() for name, value in headers.items()}
    mime = fields.get("content-type", "").partition(";")[0].strip().lower()
    return StreamFormat(
        content_type=mime or None,
        service_format=fields.get("x-track-container", "").lower() or None,
        sample_rate_hz=_scaled(fields.get("x-track-samplerate", ""), 1000, rate=True),
        bit_depth=_scaled(fields.get("x-track-bits-per-sample", "")),
        channels=_scaled(fields.get("x-track-channels", "")),
        bitrate_bps=_scaled(fields.get("x-track-bitrate", ""), 1000),
    )


def _scaled(raw: str, multiplier: int = 1, *, rate: bool = False) -> int | None:
    if len(raw) > 16 or not raw or any(c not in "0123456789." for c in raw):
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if not rate or value < 1000:
        value *= multiplier
    if not 0 < value <= 100_000_000 or value != value.to_integral_value():
        return None
    return int(value)
