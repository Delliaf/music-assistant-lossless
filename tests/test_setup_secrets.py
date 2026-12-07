"""Verify secure session import and reconfiguration. Author: Delliaf."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp
import pytest
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError
from scripts.import_lossless_har import extract_bundle
from subscription_music_dev.credentials import parse_session_bundle
from subscription_music_dev.provider import (
    CONF_CLIENT_FILE,
    CONF_DEVICE_ID,
    CONF_SESSION_FILE,
    CONF_SESSION_JSON,
    CONF_USER_AGENT,
)
from subscription_music_dev.setup_flow import run_setup
from tests import DOMAIN

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from music_assistant.mass import MusicAssistant

_ACCESS = "ui-fixture.access.signature"
_BUNDLE = json.dumps({"jwt_access": _ACCESS, "user_agent": "Fixture browser"})
_DEVICE = "365623b6-f71d-4ed1-bb60-e4e108986119"
_PATHS = {CONF_SESSION_FILE: "/fixtures/session", CONF_CLIENT_FILE: "/fixtures/client"}


def _session(submissions: list[dict[str, object]], previous: dict[str, str] | None = None) -> Mock:
    return Mock(
        context=SimpleNamespace(
            kind="setup" if previous is None else "reconfigure", setup_data=previous or {}
        ),
        form=AsyncMock(side_effect=submissions),
        finish=AsyncMock(),
        external=AsyncMock(),
    )


async def test_new_secure_form_without_paths_or_browser_handoff() -> None:
    """Show a required masked bundle and optional override with manual login instructions."""
    session = _session([{CONF_SESSION_JSON: _BUNDLE, CONF_DEVICE_ID: _DEVICE, **_PATHS}])
    await run_setup(session)
    secret, agent = session.form.await_args.args[0]
    assert secret.key == CONF_SESSION_JSON
    assert secret.type == ConfigEntryType.SECURE_STRING
    assert secret.required
    assert secret.value is None
    assert secret.default_value is None
    assert "https://lossless.am/auth" in secret.description
    assert "HttpOnly" in secret.description
    assert "not an automatic transfer" in secret.description
    assert agent.key == CONF_USER_AGENT
    assert not agent.required
    saved = session.finish.await_args.args[0]
    assert set(saved) == {CONF_SESSION_JSON, CONF_DEVICE_ID, CONF_USER_AGENT}
    assert saved[CONF_SESSION_JSON] == _BUNDLE
    assert UUID(saved[CONF_DEVICE_ID]).version == 4
    assert saved[CONF_DEVICE_ID] != _DEVICE
    session.external.assert_not_awaited()


@pytest.mark.parametrize("kind", ["imported", "legacy"])
async def test_blank_reconfigure_preserves_state_without_prefill(kind: str) -> None:
    """Keep the old credential source, override and UUID without showing stored values."""
    previous = {CONF_DEVICE_ID: _DEVICE}
    if kind == "legacy":
        previous.update(_PATHS)
    else:
        previous.update({CONF_SESSION_JSON: _BUNDLE, CONF_USER_AGENT: "Saved override"})
    session = _session(
        [{CONF_SESSION_JSON: "", CONF_USER_AGENT: "", CONF_DEVICE_ID: "ignored"}], previous
    )
    await run_setup(session)
    secret, agent = session.form.await_args.args[0]
    assert not secret.required
    assert secret.value is None
    assert secret.default_value is None
    assert agent.value is None
    session.finish.assert_awaited_once_with(previous)


async def test_invalid_replacement_does_not_replace_previous_credentials() -> None:
    """Keep the prior bundle after a validation failure, with only a static error returned."""
    previous = {CONF_SESSION_JSON: _BUNDLE, CONF_USER_AGENT: "Saved agent", CONF_DEVICE_ID: _DEVICE}
    session = _session(
        [{CONF_SESSION_JSON: '{"log":{"entries":["private-fixture"]}}'}, {}], previous
    )
    await run_setup(session)
    session.finish.assert_awaited_once_with(previous)
    second_form = session.form.await_args
    assert second_form.kwargs["errors"] == {CONF_SESSION_JSON: "lossless_session_invalid"}
    assert second_form.args[0][0].value is None
    assert "private-fixture" not in repr(second_form)
    assert _ACCESS not in repr(second_form)


async def test_activation_failure_keeps_previous_seed_available() -> None:
    """Do not prefill a rejected replacement or surface a lower-level message."""
    previous = {CONF_SESSION_JSON: _BUNDLE, CONF_USER_AGENT: "Saved agent", CONF_DEVICE_ID: _DEVICE}
    fresh = _BUNDLE.replace("ui-fixture", "replacement-fixture")
    session = _session([{CONF_SESSION_JSON: fresh}, {}], previous)
    error = SetupFlowError.__new__(SetupFlowError)
    Exception.__init__(error, "private-fixture-error")
    session.finish.side_effect = [error, None]
    await run_setup(session)
    first, second = session.finish.await_args_list
    assert first.args[0][CONF_SESSION_JSON] == fresh
    assert first.args[0][CONF_USER_AGENT] == ""
    assert first.args[0][CONF_DEVICE_ID] == _DEVICE
    assert second.args[0] == previous
    retry = session.form.await_args
    assert retry.kwargs["errors"] == {"base": "lossless_session_rejected"}
    assert retry.args[0][0].value is None
    assert "replacement-fixture" not in repr(retry)
    assert "private-fixture-error" not in repr(retry)


def test_local_har_bundle_round_trips_into_secure_session_validator() -> None:
    """Use the real local producer and real UI validator, without browser or network I/O."""
    bundle = extract_bundle(
        {
            "log": {
                "entries": [
                    {
                        "request": {
                            "url": "https://lossless.am/api/me",
                            "headers": [{"name": "User-Agent", "value": "Fixture browser"}],
                            "cookies": [
                                {"name": "jwt_access", "value": _ACCESS},
                                {"name": "jwt_refresh", "value": "fixture.refresh.signature"},
                            ],
                        }
                    }
                ]
            }
        }
    )
    credentials = parse_session_bundle(json.dumps(bundle))
    assert credentials.access_token == _ACCESS
    assert credentials.refresh_token == "fixture.refresh.signature"  # noqa: S105 - synthetic test fixture
    assert credentials.user_agent == "Fixture browser"
    assert credentials.has_session == "1"


async def test_real_ma_encrypted_provider_config_round_trip(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise real MA encryption, instance creation and provider readback with no HTTP."""
    device: dict[str, Any] = {}

    async def request(method: str, url: str, **kwargs: Any) -> Any:
        path = urlsplit(url).path
        if method == "GET" and path == "/api/me":
            body: dict[str, Any] = {"user": {"id": 7, "alternative_search": False}}
        elif path.startswith("/api/devices/") and method in {"GET", "PUT"}:
            if method == "PUT":
                device.update(kwargs["json"])
            if not device:
                return SimpleNamespace(status=404, headers={}, close=Mock())
            body = {"device": {**device, "device_id": path.rsplit("/", 1)[-1]}}
        else:
            raise AssertionError("Unexpected HTTP in encrypted-config test")

        async def chunks(_size: int) -> AsyncIterator[bytes]:
            yield json.dumps(body).encode()

        return SimpleNamespace(
            status=200,
            headers={},
            content_length=None,
            content=SimpleNamespace(iter_chunked=chunks),
            close=Mock(),
        )

    # Replace aiohttp's transport, not any Music Assistant module or provider class.
    monkeypatch.setattr(aiohttp.ClientSession, "request", AsyncMock(side_effect=request))
    session = _session([{CONF_SESSION_JSON: _BUNDLE}])
    await run_setup(session)
    values: dict[str, str] = session.finish.await_args.args[0]
    encrypted = {key: mass.config.encrypt_string(value) for key, value in values.items()}
    assert _ACCESS not in str(encrypted)
    # Use the same real instance-creation boundary that receives the encrypted finish values.
    config = await mass.config._create_provider_instance(DOMAIN, {}, setup_data=encrypted)  # noqa: SLF001
    provider = mass.get_provider(config.instance_id)
    assert provider is not None
    assert provider.get_setup_value(CONF_SESSION_JSON) == _BUNDLE
    public = next(
        item
        for item in await mass.config.get_provider_configs()
        if item.instance_id == config.instance_id
    ).to_dict()
    assert "setup_data" not in public
    assert _ACCESS not in repr(public)
    assert CONF_SESSION_JSON not in [entry.key for entry in await provider.get_config_entries()]
