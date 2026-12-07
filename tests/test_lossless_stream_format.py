"""Verify stream metadata against synthetic headers based on the observed API."""

from subscription_music_dev.lossless_stream import StreamFormat, parse_stream_format


def test_flac_inside_mp4_is_not_raw_flac() -> None:
    """Use MIME for the transport and keep the advertised codec label separate."""
    assert parse_stream_format(
        {
            "Content-Type": "audio/mp4; charset=binary",
            "X-Track-Container": "FLAC",
            "X-Track-Samplerate": "44.1",
            "X-Track-Bits-Per-Sample": "16",
            "X-Track-Channels": "2",
            "X-Track-Bitrate": "1040",
        }
    ) == StreamFormat("audio/mp4", "flac", 44100, 16, 2, 1_040_000)


def test_missing_or_invalid_fields_stay_unknown() -> None:
    """Do not silently invent stereo, CD quality or a raw FLAC container."""
    assert parse_stream_format(
        {
            "content-type": "application/octet-stream",
            "x-track-container": "flac",
            "x-track-samplerate": "NaN",
            "x-track-bits-per-sample": "bizarre",
            "x-track-channels": "0",
            "x-track-bitrate": "-100",
        }
    ) == StreamFormat("application/octet-stream", "flac", None, None, None, None)
    assert parse_stream_format({}) == StreamFormat(None, None, None, None, None, None)


def test_sample_rate_units_are_normalized() -> None:
    """Read both a rate in Hz and the documented kHz-style header."""
    assert parse_stream_format({"X-Track-Samplerate": "96"}).sample_rate_hz == 96000
    assert parse_stream_format({"X-Track-Samplerate": "48000"}).sample_rate_hz == 48000
    assert parse_stream_format({"X-Track-Samplerate": "44.1002"}).sample_rate_hz is None
