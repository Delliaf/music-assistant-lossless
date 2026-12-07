"""Verify private session loading without real account credentials."""

import json
from pathlib import Path

import pytest

from subscription_music_dev.credentials import load_credentials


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


def test_symlinks_are_not_credentials(tmp_path: Path) -> None:
    """Reject a redirected final component rather than reading another file."""
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(OSError, match="Too many levels"):
        load_credentials(str(link), str(target))


@pytest.mark.parametrize("value", [None, "invalid private value", 42])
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
