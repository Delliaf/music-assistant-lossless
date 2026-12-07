"""Lossless.am streaming provider entry point."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import ProviderFeature

from .provider import LosslessMusicProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize an authenticated catalogue, personal library and streaming source."""
    return LosslessMusicProvider(
        mass,
        manifest,
        config,
        {
            ProviderFeature.SEARCH,
            ProviderFeature.ARTIST_TOPTRACKS,
            ProviderFeature.BROWSE,
            ProviderFeature.RECOMMENDATIONS,
            ProviderFeature.LIBRARY_ARTISTS,
            ProviderFeature.LIBRARY_ALBUMS,
            ProviderFeature.LIBRARY_TRACKS,
            ProviderFeature.LIBRARY_PLAYLISTS,
        },
    )
