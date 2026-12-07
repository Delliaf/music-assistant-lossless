"""Load the provider and its setup form in the real pinned Music Assistant server."""

from music_assistant_models.enums import ProviderTier

from music_assistant.mass import MusicAssistant
from tests import DOMAIN


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the module as an external community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_source_requires_explicit_setup(mass: MusicAssistant) -> None:
    """A sessionless instance is not silently created or replaced by test tones."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.step_id == "user"
    assert step.result is None
