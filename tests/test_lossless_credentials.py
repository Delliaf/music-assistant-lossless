"""Verify private session loading without real account credentials."""

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest


def _load_module(name: str) -> ModuleType:
    path = Path(__file__).parents[1] / "subscription_music_dev" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"lossless_bundle_test_{name}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CREDENTIALS = _load_module("credentials")
load_credentials = _CREDENTIALS.load_credentials
parse_session_bundle = _CREDENTIALS.parse_session_bundle
_ACCESS = "fixture.access.signature"
_REFRESH = "fixture.refresh.signature"
_BUNDLE = json.dumps(
    {"jwt_access": _ACCESS, "jwt_refresh": _REFRESH, "user_agent": "Fixture agent"}
)
_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix", reason="Legacy seed permissions are POSIX-only"
)


@_POSIX_ONLY
def test_private_files_and_redacted_repr(tmp_path: Path) -> None:
    """Owner-only files load both tokens without rewriting or exposing the seed."""
    session = tmp_path / "session.json"
    client = tmp_path / "client.json"
    session.write_text(
        json.dumps(
            {
                "jwt_access": "fixture.access.signature",
                "jwt_refresh": "fixture.refresh.signature",
                "has_session": "1",
            }
        ),
        encoding="utf-8",
    )
    client.write_text(json.dumps({"user_agent": "Fixture client"}), encoding="utf-8")
    session.chmod(0o600)
    client.chmod(0o600)
    loaded = load_credentials(str(session), str(client))
    assert loaded.access_token == "fixture.access.signature"  # noqa: S105 - synthetic fixture
    assert loaded.refresh_token == "fixture.refresh.signature"  # noqa: S105 - synthetic fixture
    assert "fixture.access.signature" not in repr(loaded)
    assert "refresh" not in repr(loaded)
    session.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        load_credentials(str(session), str(client))


@_POSIX_ONLY
def test_symlinks_are_not_credentials(tmp_path: Path) -> None:
    """Reject a redirected final component rather than reading another file."""
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(OSError, match="Too many levels"):
        load_credentials(str(link), str(target))


@pytest.mark.parametrize("value", [None, "invalid private value", 42])
@_POSIX_ONLY
def test_optional_refresh_accepts_missing_but_rejects_malformed(
    tmp_path: Path, value: object
) -> None:
    """Do not silently treat an invalid provisioned refresh cookie as absent."""
    session = tmp_path / "session.json"
    client = tmp_path / "client.json"
    seed = {"jwt_access": "fixture.access.signature"}
    session.write_text(json.dumps(seed), encoding="utf-8")
    client.write_text(json.dumps({"user_agent": "Fixture client"}), encoding="utf-8")
    session.chmod(0o600)
    client.chmod(0o600)
    assert load_credentials(str(session), str(client)).refresh_token is None
    session.write_text(json.dumps({**seed, "jwt_refresh": value}), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid refresh credential") as error:
        load_credentials(str(session), str(client))
    assert "invalid private value" not in str(error.value)


def test_imported_bundle_is_minimal_and_redacted() -> None:
    """Use bundle UA unless a valid explicit override is supplied."""
    loaded = parse_session_bundle(_BUNDLE)
    assert loaded.access_token == _ACCESS
    assert loaded.refresh_token == _REFRESH
    assert loaded.has_session == "1"
    assert _ACCESS not in repr(loaded)
    assert _REFRESH not in repr(loaded)
    assert parse_session_bundle(_BUNDLE, "  ").user_agent == "Fixture agent"
    assert parse_session_bundle(_BUNDLE, "Override").user_agent == "Override"
    minimal = json.dumps({"jwt_access": _ACCESS, "has_session": "yes"})
    assert parse_session_bundle(minimal, "Override").refresh_token is None
    assert parse_session_bundle(minimal, "Override").has_session == "yes"
    value = 'Agent ({[test]}), quote " and slash \\'
    assert (
        parse_session_bundle(json.dumps({"jwt_access": _ACCESS, "user_agent": value})).user_agent
        == value
    )


@pytest.mark.parametrize(
    ("bundle", "override"),
    [
        ({"jwt_access": _ACCESS}, "Fixture"),
        ("", None),
        ("[]", None),
        ('{"jwt_access":"fixture.access.signature","jwt_acces\\u0073":"private-value"}', "Fixture"),
        (json.dumps({"log": {"entries": []}}), "Fixture"),
        ('{"jwt_access":' + "[" * 1000, "Fixture"),
        (json.dumps({"jwt_access": _ACCESS, "private-value": "bulk"}), "Fixture"),
        (json.dumps({"jwt_refresh": _REFRESH, "user_agent": "Fixture"}), None),
        (json.dumps({"jwt_access": True}), "Fixture"),
        (json.dumps({"jwt_access": "private-value"}), "Fixture"),
        (json.dumps({"jwt_access": _ACCESS, "jwt_refresh": None}), "Fixture"),
        (json.dumps({"jwt_access": _ACCESS, "jwt_refresh": "private-value"}), "Fixture"),
        (json.dumps({"jwt_access": _ACCESS, "has_session": 1}), "Fixture"),
        (json.dumps({"jwt_access": _ACCESS}), None),
        (json.dumps({"jwt_access": _ACCESS, "user_agent": None}), "Fixture"),
        (_BUNDLE, True),
        (_BUNDLE, "private-value\r\n"),
        (_BUNDLE, "\n"),
        (_BUNDLE, "X" * 513),
        pytest.param(" " * (21 * 1024) + _BUNDLE, "Fixture", id="oversized-characters"),
        pytest.param('{"user_agent":"' + "界" * 8000 + '"}', "Fixture", id="oversized-utf8"),
        pytest.param("\ud800", "Fixture", id="invalid-unicode"),
    ],
)
def test_imported_bundle_rejects_invalid_input_without_echo(
    bundle: object, override: object
) -> None:
    """Reject nonminimal, ambiguous, malformed, oversized and control-character input."""
    with pytest.raises(ValueError, match=r"session|Session|User-Agent|credential") as error:
        parse_session_bundle(bundle, override)
    assert "private-value" not in str(error.value)
    assert _ACCESS not in str(error.value)
    assert _REFRESH not in str(error.value)


async def test_imported_rotation_recovers_only_same_server_instance_and_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rotate with no plaintext seed, then reopen under the exact binding only."""
    auth_module = _load_module("auth_session")
    if os.name == "nt":
        monkeypatch.setattr(auth_module, "_check_directory", lambda path: path.mkdir(exist_ok=True))
        monkeypatch.setattr(auth_module, "_private", lambda _stat, _mask: True)
        monkeypatch.setattr(auth_module, "_sync_directory", lambda _path: None)
    factory = auth_module.AuthSession.open_imported
    seed = parse_session_bundle(_BUNDLE)
    opened = await factory(tmp_path, seed, server_id="server", instance_id="provider")
    assert not list(tmp_path.rglob("*.json"))

    async def exchange(provided: str) -> tuple[str, str]:
        assert provided == _REFRESH
        return "rotated.access.signature", "rotated.refresh.signature"

    assert await opened.refresh_after(seed.access_token, exchange) == 0
    auth_module._SESSIONS.clear()  # noqa: SLF001 - force a cold read
    reopened = await factory(tmp_path, seed, server_id="server", instance_id="provider")
    assert reopened.access_token == "rotated.access.signature"  # noqa: S105 - synthetic fixture
    for server, instance in [("other", "provider"), ("server", "other")]:
        separate = await factory(tmp_path, seed, server_id=server, instance_id=instance)
        assert separate.access_token == _ACCESS
    edited = parse_session_bundle(_BUNDLE.replace(_ACCESS, "updated.access.signature"))
    replacement = await factory(tmp_path, edited, server_id="server", instance_id="provider")
    assert replacement.access_token == edited.access_token
    (persisted,) = tmp_path.rglob("*.json")
    assert _ACCESS not in persisted.read_text(encoding="utf-8")
