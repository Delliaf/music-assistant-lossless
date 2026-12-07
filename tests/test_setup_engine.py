"""Exercise Lossless setup through Music Assistant's real setup-flow engine."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp
from music_assistant_models.enums import ConfigEntryType, FlowStepType

if TYPE_CHECKING:
    import pytest

from music_assistant.constants import CONF_PROVIDERS, ENCRYPT_SUFFIX
from subscription_music_dev.provider import (
    CONF_DEVICE_ID,
    CONF_SESSION_JSON,
    CONF_USER_AGENT,
)
from tests import DOMAIN

_ACCESS = "ui-fixture.access.signature"
_REPLACEMENT_ACCESS = "replacement-fixture.access.signature"
_BUNDLE = json.dumps({"jwt_access": _ACCESS, "user_agent": "Fixture browser"})
_REPLACEMENT_BUNDLE = json.dumps(
    {"jwt_access": _REPLACEMENT_ACCESS, "user_agent": "Replacement browser"}
)


def _response(status: int, body: dict[str, Any] | None = None) -> Any:
    """Return the small aiohttp response surface consumed by LosslessClient."""

    async def chunks(_size: int) -> AsyncIterator[bytes]:
        yield json.dumps(body or {}).encode()

    return SimpleNamespace(
        status=status,
        headers={},
        content_length=None,
        content=SimpleNamespace(iter_chunked=chunks),
        close=Mock(),
    )


async def test_real_setup_flow_encrypts_and_reconfigures_without_secret_prefill(  # noqa: PLR0915
    mass: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drive setup, rejected/accepted reconfiguration and encrypted config readback."""
    device: dict[str, Any] = {}
    requests: list[tuple[str, str]] = []

    async def request(method: str, url: str, **kwargs: Any) -> Any:
        path = urlsplit(url).path
        requests.append((method, path))
        if method == "GET" and path == "/api/me":
            return _response(200, {"user": {"id": 7, "alternative_search": False}})
        if method == "GET" and path == "/api/me/library":
            return _response(
                200, {"artists": [], "albums": [], "playlists": [], "user_playlists": []}
            )
        if method == "GET" and path == "/api/me/playlists/liked":
            return _response(200, {"tracks": []})
        if path.startswith("/api/devices/"):
            if method == "PUT":
                device.clear()
                device.update(kwargs["json"])
            elif method != "GET":
                raise AssertionError(f"Unexpected method in setup test: {method}")
            if not device:
                return _response(404)
            device_id = path.rsplit("/", 1)[-1]
            return _response(200, {"device": {**device, "device_id": device_id}})
        raise AssertionError(f"Unexpected HTTP in setup test: {method} {path}")

    # Replace only aiohttp's transport; setup and provider loading remain real.
    monkeypatch.setattr(aiohttp.ClientSession, "request", AsyncMock(side_effect=request))

    first = await mass.config.setup_provider(DOMAIN)
    assert first.type == FlowStepType.FORM
    first_form = await mass.config.get_setup_flow(first.flow_id)
    secret = next(entry for entry in first_form.entries if entry.key == CONF_SESSION_JSON)
    assert secret.type == ConfigEntryType.SECURE_STRING
    assert secret.required
    assert secret.value is None
    assert secret.default_value is None

    invalid_inputs = [
        '{"log":{"entries":["har-fixture-never-echo"]}}',
        '{"jwt_access":"nested-fixture.never-echo.signature","user_agent":"Fixture","extra":{"x":1}}',
    ]
    for invalid in invalid_inputs:
        step = await mass.config.submit_setup_flow(first.flow_id, {CONF_SESSION_JSON: invalid})
        assert step.type == FlowStepType.FORM
        assert step.errors == {CONF_SESSION_JSON: "lossless_session_invalid"}
        assert invalid not in repr(step)
        assert "har-fixture-never-echo" not in repr(step)
        assert "nested-fixture.never-echo.signature" not in repr(step)
        safe_secret = next(entry for entry in step.entries if entry.key == CONF_SESSION_JSON)
        assert safe_secret.value is None
        assert safe_secret.default_value is None

    finish = await mass.config.submit_setup_flow(first.flow_id, {CONF_SESSION_JSON: _BUNDLE})
    assert finish.type == FlowStepType.FINISH
    assert finish.result is not None
    instance_id = finish.result["instance_id"]
    assert instance_id

    raw_config = mass.config.get(f"{CONF_PROVIDERS}/{instance_id}")
    encrypted_session = raw_config["setup_data"][CONF_SESSION_JSON]
    assert encrypted_session.startswith(ENCRYPT_SUFFIX)
    assert mass.config.decrypt_string(encrypted_session) == _BUNDLE
    device_id = mass.config.decrypt_string(raw_config["setup_data"][CONF_DEVICE_ID])
    assert UUID(device_id).version == 4
    provider = mass.get_provider(instance_id)
    assert provider is not None
    assert provider.get_setup_value(CONF_SESSION_JSON) == _BUNDLE
    assert provider.get_setup_value(CONF_DEVICE_ID) == device_id

    public_configs = await mass.config.get_provider_configs(provider_domain=DOMAIN)
    public = next(
        config for config in public_configs if config.instance_id == instance_id
    ).to_dict()
    assert "setup_data" not in public
    assert _ACCESS not in repr(public)

    # Reconfigure with a blank seed: the real run_setup/finish handler must keep both
    # the encrypted credential and the existing per-instance native device identity.
    reconfigure = await mass.config.reconfigure_provider(instance_id)
    assert reconfigure.type == FlowStepType.FORM
    reconfigure_form = await mass.config.get_setup_flow(reconfigure.flow_id)
    reconfigure_secret = next(
        entry for entry in reconfigure_form.entries if entry.key == CONF_SESSION_JSON
    )
    assert not reconfigure_secret.required
    assert reconfigure_secret.value is None
    assert reconfigure_secret.default_value is None
    kept = await mass.config.submit_setup_flow(
        reconfigure.flow_id,
        {CONF_SESSION_JSON: "", CONF_USER_AGENT: "", CONF_DEVICE_ID: "ignored"},
    )
    assert kept.type == FlowStepType.FINISH
    kept_config = mass.config.get(f"{CONF_PROVIDERS}/{instance_id}")
    assert mass.config.decrypt_string(kept_config["setup_data"][CONF_SESSION_JSON]) == _BUNDLE
    assert mass.config.decrypt_string(kept_config["setup_data"][CONF_DEVICE_ID]) == device_id

    # A rejected replacement must not persist; a subsequent valid submission does.
    replacement_flow = await mass.config.reconfigure_provider(instance_id)
    rejected = await mass.config.submit_setup_flow(
        replacement_flow.flow_id,
        {CONF_SESSION_JSON: '{"log":{"entries":["replacement-har-fixture"]}}'},
    )
    assert rejected.type == FlowStepType.FORM
    assert rejected.errors == {CONF_SESSION_JSON: "lossless_session_invalid"}
    assert "replacement-har-fixture" not in repr(rejected)
    unchanged = mass.config.get(f"{CONF_PROVIDERS}/{instance_id}")
    assert mass.config.decrypt_string(unchanged["setup_data"][CONF_SESSION_JSON]) == _BUNDLE

    replaced = await mass.config.submit_setup_flow(
        replacement_flow.flow_id,
        {CONF_SESSION_JSON: _REPLACEMENT_BUNDLE},
    )
    assert replaced.type == FlowStepType.FINISH
    final_config = mass.config.get(f"{CONF_PROVIDERS}/{instance_id}")
    assert mass.config.decrypt_string(final_config["setup_data"][CONF_SESSION_JSON]) == (
        _REPLACEMENT_BUNDLE
    )
    assert mass.config.decrypt_string(final_config["setup_data"][CONF_DEVICE_ID]) == device_id
    assert _REPLACEMENT_ACCESS not in repr(
        next(
            config
            for config in await mass.config.get_provider_configs(provider_domain=DOMAIN)
            if config.instance_id == instance_id
        ).to_dict()
    )
    assert any(method == "PUT" and path.startswith("/api/devices/") for method, path in requests)
