"""Require usable native-library capabilities rather than a search-only source."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import Mock

from music_assistant_models.enums import ProviderFeature

if TYPE_CHECKING:
    import pytest

import subscription_music_dev


async def test_setup_exposes_personal_library_and_browse(monkeypatch: pytest.MonkeyPatch) -> None:
    """The native Sync and Browse actions must have implemented provider capabilities."""
    factory = Mock()
    monkeypatch.setattr(subscription_music_dev, "LosslessMusicProvider", factory)
    mass, manifest, config = (Mock() for _ in range(3))
    await subscription_music_dev.setup(mass, manifest, config)
    features = factory.call_args.args[3]
    assert ProviderFeature.LIBRARY_TRACKS in features
    assert ProviderFeature.BROWSE in features
