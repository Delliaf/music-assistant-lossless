"""Transport privacy and cancellation regressions, without real credentials."""

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import aiohttp
import pytest

from subscription_music_dev import client


async def test_body_failure_does_not_expose_request_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide a lower-level payload error that embeds a private signed address."""
    monkeypatch.setattr(
        client,
        "_read_body",
        AsyncMock(side_effect=aiohttp.ClientPayloadError("private-fixture-address")),
    )
    with pytest.raises(client.LosslessError, match="Incomplete response") as error:
        await client._read_limited(cast("aiohttp.ClientResponse", SimpleNamespace(status=206)), 64)  # noqa: SLF001 - regression seam
    assert "private-fixture-address" not in str(error.value)
    assert error.value.status == 206


async def test_cancel_is_not_converted_to_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancellation must continue to unwind the provider and close its requests."""
    monkeypatch.setattr(client, "_read_body", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await client._read_limited(cast("aiohttp.ClientResponse", SimpleNamespace(status=200)), 64)  # noqa: SLF001 - regression seam
