"""Exercise native device setup and lifecycle against synthetic dependencies."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock, call
from uuid import UUID

import aiohttp
import pytest
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import LoginFailed, ResourceTemporarilyUnavailable

from music_assistant.mass import MusicAssistant
from subscription_music_dev import provider as module
from subscription_music_dev import setup_flow
from subscription_music_dev.auth_session import AuthSession
from subscription_music_dev.client import LosslessError, NativeQuality
from subscription_music_dev.credentials import Credentials
from subscription_music_dev.provider import (
    CONF_DEVICE_ID,
    CONF_NATIVE_QUALITY,
    CONF_SESSION_JSON,
    CONF_SOURCE_MODE,
    CONF_USER_AGENT,
)

_DEVICE_ID = UUID("365623b6-f71d-4ed1-bb60-e4e108986119")
_SETUP_FILES = {"session_file": "/fixtures/session", "client_config_file": "/fixtures/client"}


def _instance(
    *,
    server: str = "fixture-server",
    instance_id: str = "fixture-instance",
    saved: str | None = str(_DEVICE_ID),
    quality: object = None,
) -> Any:
    instance: Any = object.__new__(module.LosslessMusicProvider)
    instance.mass = SimpleNamespace(server_id=server, storage_path="/fixture/storage")
    instance.manifest = SimpleNamespace(domain="subscription_music_dev")
    instance.config = SimpleNamespace(instance_id=instance_id, get_value=Mock(return_value=quality))
    setup_values = {**_SETUP_FILES, CONF_DEVICE_ID: saved}
    instance.get_setup_value = setup_values.get
    return instance


@pytest.fixture
def offline_lifecycle(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    """Use one synthetic HTTP session and API, never local credentials or real requests."""
    fake_http = Mock(close=AsyncMock())
    fake_api = Mock(
        validate=AsyncMock(return_value=7),
        enable_source_search=AsyncMock(),
        configure_device=AsyncMock(),
        remove_device=AsyncMock(),
        drain=AsyncMock(),
    )
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kwargs: fake_http)
    monkeypatch.setattr(module, "LosslessClient", lambda *_args, **_kwargs: fake_api)
    monkeypatch.setattr(
        module,
        "load_credentials",
        lambda *_args: Credentials("fixture.access.signature", "Fixture"),
    )
    return fake_http, fake_api


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_initialization_closes_session(
    offline_lifecycle: tuple[Mock, Mock], *, cancel: bool
) -> None:
    """Both authentication failure and cancellation close the provider-owned session."""
    fake_http, fake_api = offline_lifecycle
    fake_api.validate.side_effect = (
        asyncio.CancelledError() if cancel else LosslessError(status=401)
    )
    instance = _instance()
    with pytest.raises(asyncio.CancelledError if cancel else LoginFailed):
        await instance.handle_async_init()
    fake_api.configure_device.assert_not_awaited()
    fake_http.close.assert_awaited_once()
    assert instance._http is None  # noqa: SLF001 - lifecycle regression seam


async def test_native_quality_option_declares_the_three_preferences() -> None:
    """Expose maximum by default and distinguish the legacy name from the codec."""
    entry, sources = await _instance().get_config_entries()
    assert entry.key == CONF_NATIVE_QUALITY
    assert entry.type == ConfigEntryType.STRING
    assert entry.default_value == "mqa"
    assert [option.value for option in entry.options] == ["mqa", "flac", "mp3"]
    assert "not an MQA" in entry.description
    assert sources.key == CONF_SOURCE_MODE
    assert sources.type == ConfigEntryType.STRING
    assert sources.default_value == "both"
    assert [option.value for option in sources.options] == ["both", "main", "alt2"]
    assert "account-wide" in sources.description


@pytest.mark.parametrize("value", [None, "mqa", "flac", "mp3"])
async def test_configured_quality_only_applies_after_login(
    offline_lifecycle: tuple[Mock, Mock], value: str | None
) -> None:
    """The selected native preference is applied during initialization, not prefetch."""
    http, api = offline_lifecycle
    instance = _instance(quality=value)
    instance.config.get_value.side_effect = {CONF_NATIVE_QUALITY: value}.get
    await instance.handle_async_init()
    assert api.mock_calls == [
        call.validate(),
        call.enable_source_search(ANY),
        call.configure_device(_DEVICE_ID, NativeQuality(value or "mqa")),
    ]
    assert instance._device_id == _DEVICE_ID  # noqa: SLF001 - verified state
    await instance.unload()
    http.close.assert_awaited_once()
    api.remove_device.assert_not_awaited()


@pytest.mark.parametrize("value", ["auto", "", "bad-fixture-value", False])
async def test_invalid_native_quality_fails_before_network(
    offline_lifecycle: tuple[Mock, Mock], value: object
) -> None:
    """Never interpret an invalid configured value as a valid native preference."""
    _, api = offline_lifecycle
    with pytest.raises(LoginFailed, match=r"Invalid Lossless\.am native quality"):
        await _instance(quality=value).handle_async_init()
    api.validate.assert_not_awaited()


@pytest.mark.parametrize("mode", ["main", "alt2"])
async def test_selected_search_mode_preserves_maximum_quality(
    offline_lifecycle: tuple[Mock, Mock], mode: str
) -> None:
    """Search choices must not change the default native streaming quality."""
    _, api = offline_lifecycle
    instance = _instance()
    instance.config.get_value.side_effect = {CONF_SOURCE_MODE: mode}.get
    await instance.handle_async_init()
    assert instance._source_mode.value == mode  # noqa: SLF001 - config seam
    api.configure_device.assert_awaited_once_with(_DEVICE_ID, NativeQuality.MAXIMUM)
    await instance.unload()


async def test_legacy_config_missing_option_defaults_to_maximum(
    offline_lifecycle: tuple[Mock, Mock],
) -> None:
    """Existing instances may not have a persisted native quality option."""
    _, api = offline_lifecycle
    instance = _instance()
    instance.config.get_value.side_effect = KeyError(CONF_NATIVE_QUALITY)
    await instance.handle_async_init()
    api.configure_device.assert_awaited_once_with(_DEVICE_ID, NativeQuality.MAXIMUM)
    await instance.unload()


def test_legacy_identity_is_stable_and_isolated() -> None:
    """Keep reloads stable but separate both provider instances and MA servers."""
    first = _instance(saved=None)._native_device_id()  # noqa: SLF001 - identity seam
    assert first.version == 5
    assert first == _instance(saved=None)._native_device_id()  # noqa: SLF001
    assert first != _instance(saved=None, instance_id="other")._native_device_id()  # noqa: SLF001
    assert first != _instance(saved=None, server="other")._native_device_id()  # noqa: SLF001
    with pytest.raises(LoginFailed, match="stable Music Assistant identity"):
        _instance(saved=None, server="")._native_device_id()  # noqa: SLF001
    with pytest.raises(LoginFailed, match="Invalid stored"):
        _instance(saved="bad-fixture-id")._native_device_id()  # noqa: SLF001


async def test_legacy_identity_uses_pinned_server_fixture(mass: MusicAssistant) -> None:
    """A pre-existing provider can derive an identity with the actual MA server object."""
    instance = _instance(saved=None)
    instance.mass = mass
    first = instance._native_device_id()  # noqa: SLF001 - real-server migration seam
    assert first.version == 5
    assert first == instance._native_device_id()  # noqa: SLF001


async def test_setup_allocates_distinct_private_device_ids() -> None:
    """The setup flow generates UUIDs itself, not from UI data or private paths."""
    allocated = set()
    for _ in range(2):
        session = Mock(context=SimpleNamespace(kind="setup", setup_data={}))
        session.form = AsyncMock(
            return_value={
                CONF_SESSION_JSON: json.dumps(
                    {"jwt_access": "fixture.access.signature", "user_agent": "Fixture"}
                ),
                CONF_DEVICE_ID: str(_DEVICE_ID),
            }
        )
        session.finish = AsyncMock()
        await setup_flow.run_setup(session)
        saved = session.finish.await_args.args[0]
        device_id = UUID(saved[CONF_DEVICE_ID])
        assert device_id.version == 4
        assert device_id != _DEVICE_ID
        assert CONF_DEVICE_ID not in [entry.key for entry in session.form.await_args.args[0]]
        allocated.add(device_id)
    assert len(allocated) == 2


@pytest.mark.parametrize("saved", [None, str(_DEVICE_ID)])
async def test_reconfigure_keeps_existing_or_legacy_identity(saved: str | None) -> None:
    """Do not allocate a new device on reconfiguration, including legacy configs."""
    previous = {**_SETUP_FILES, **({CONF_DEVICE_ID: saved} if saved is not None else {})}
    session = Mock(context=SimpleNamespace(kind="reconfigure", setup_data=previous))
    session.form = AsyncMock(return_value={CONF_SESSION_JSON: ""})
    session.finish = AsyncMock()
    await setup_flow.run_setup(session)
    session.finish.assert_awaited_once_with(previous)


async def test_imported_session_takes_precedence_without_legacy_file_io(
    offline_lifecycle: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Load secure setup data and pass its refresh session to the existing HTTP client."""
    _, api = offline_lifecycle
    instance = _instance()
    refresh = "imported.refresh.signature"
    bundle = json.dumps(
        {
            "jwt_access": "imported.access.signature",
            "jwt_refresh": refresh,
            "user_agent": "User-Agent from bundle",
        }
    )
    instance.get_setup_value = {
        **_SETUP_FILES,
        CONF_DEVICE_ID: str(_DEVICE_ID),
        CONF_SESSION_JSON: bundle,
        CONF_USER_AGENT: "Override",
    }.get
    denied = Mock(side_effect=AssertionError("No legacy auth file I/O expected"))
    open_imported = AsyncMock(return_value=Mock())
    factory = Mock(return_value=api)
    monkeypatch.setattr(module, "load_credentials", denied)
    monkeypatch.setattr(AuthSession, "open", denied)
    monkeypatch.setattr(AuthSession, "open_imported", open_imported)
    monkeypatch.setattr(module, "LosslessClient", factory)
    await instance.handle_async_init()
    open_imported.assert_awaited_once_with(
        Path("/fixture/storage"),
        Credentials("imported.access.signature", "Override", refresh_token=refresh),
        server_id="fixture-server",
        instance_id="fixture-instance",
    )
    assert factory.call_args.kwargs["auth_session"] is open_imported.return_value
    assert factory.call_args.kwargs["user_agent"] == "Override"
    denied.assert_not_called()
    await instance.unload()


async def test_invalid_imported_session_does_not_fall_back_to_legacy(
    offline_lifecycle: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not silently authenticate to a different seed when saved UI data is malformed."""
    _, api = offline_lifecycle
    instance = _instance()
    instance.get_setup_value = {
        **_SETUP_FILES,
        CONF_DEVICE_ID: str(_DEVICE_ID),
        CONF_SESSION_JSON: "invalid-fixture-private-value",
    }.get
    denied = Mock(side_effect=AssertionError("Unexpected legacy fallback"))
    monkeypatch.setattr(module, "load_credentials", denied)
    with pytest.raises(LoginFailed, match=r"Invalid Lossless\.am session") as error:
        await instance.handle_async_init()
    assert "invalid-fixture-private-value" not in str(error.value)
    denied.assert_not_called()
    api.validate.assert_not_awaited()


@pytest.mark.parametrize("operation", ["configure_device", "remove_device"])
@pytest.mark.parametrize("failure", ["cancel", "request"])
async def test_device_lifecycle_failure_closes_http_and_preserves_cancellation(
    offline_lifecycle: tuple[Mock, Mock], operation: str, failure: str
) -> None:
    """Device request failures do not leak the HTTP session or private response text."""
    http, api = offline_lifecycle
    instance = _instance()
    getattr(api, operation).side_effect = (
        asyncio.CancelledError() if failure == "cancel" else LosslessError("private-fixture-url")
    )
    expected = asyncio.CancelledError if failure == "cancel" else ResourceTemporarilyUnavailable
    if operation == "remove_device":
        await instance.handle_async_init()
        with pytest.raises(expected) as caught:
            await instance.unload(is_removed=True)
    else:
        with pytest.raises(expected) as caught:
            await instance.handle_async_init()
    assert "private-fixture-url" not in str(caught.value)
    assert instance._device_id is None  # noqa: SLF001 - lifecycle regression seam
    http.close.assert_awaited_once()


async def test_removal_deletes_only_verified_device(offline_lifecycle: tuple[Mock, Mock]) -> None:
    """Normal unload is non-destructive; explicit removal deletes only the verified UUID."""
    http, api = offline_lifecycle
    instance = _instance()
    await instance.handle_async_init()
    await instance.unload(is_removed=True)
    await instance.unload(is_removed=True)
    api.remove_device.assert_awaited_once_with(_DEVICE_ID)
    http.close.assert_awaited_once()


async def test_unload_does_not_close_http_while_search_is_draining(
    offline_lifecycle: tuple[Mock, Mock],
) -> None:
    """Keep the HTTP session available for restoration before removing the device."""
    http, api = offline_lifecycle
    instance = _instance()
    entered, restored = asyncio.Event(), asyncio.Event()

    async def finish_restoration() -> None:
        entered.set()
        await restored.wait()

    api.drain.side_effect = finish_restoration
    await instance.handle_async_init()
    async with asyncio.timeout(10):
        unload = asyncio.create_task(instance.unload(is_removed=True))
        await entered.wait()
        http.close.assert_not_awaited()
        api.remove_device.assert_not_awaited()
        restored.set()
        await unload
    api.remove_device.assert_awaited_once_with(_DEVICE_ID)
    http.close.assert_awaited_once()
