"""
Enable the server's test fixture.

`mass` gives a started server in dev mode with this repository as its local provider folder.
"""

import pytest

from music_assistant.controllers.community_catalog.controller import CommunityCatalogController

pytest_plugins = ["music_assistant.testing"]


@pytest.fixture(autouse=True)
def offline_catalog_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the real dev-provider loader but do not fetch the public catalogue in tests."""
    monkeypatch.setattr(CommunityCatalogController, "_needs_index", lambda _self: False)
