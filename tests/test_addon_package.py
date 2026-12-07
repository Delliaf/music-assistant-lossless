"""Deterministic packaging and safe extraction regression tests."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tarfile
from pathlib import Path

import pytest

from music_assistant_lossless.extract_provider import extract_provider
from scripts import package_addon
from scripts.package_addon import (
    ALLOWLIST,
    ARCHIVE,
    PROVIDER_DIR,
    SOURCE,
    build_archive,
    canonical_source_hash,
    normalized_source_bytes,
    validate_archive,
)


def test_canonical_source_hash_covers_exact_allowlist() -> None:
    """The archive input hash must track the canonical provider files."""
    expected = hashlib.sha256()
    for relative in ALLOWLIST:
        data = normalized_source_bytes(SOURCE / relative)
        expected.update(relative.encode("utf-8"))
        expected.update(b"\0")
        expected.update(data)
        expected.update(b"\0")
    assert canonical_source_hash() == expected.hexdigest()


def test_archive_contains_only_canonical_provider_files(tmp_path: Path) -> None:
    """The archive embeds exact canonical bytes without mutating the committed artifact."""
    archive_path = tmp_path / "provider-source.tar.gz"
    build_archive(destination=archive_path)
    expected = {f"{PROVIDER_DIR}/{relative}" for relative in ALLOWLIST}
    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()
        assert {member.name for member in members} == expected
        assert len(members) == len(expected)
        for relative in ALLOWLIST:
            member = archive.extractfile(f"{PROVIDER_DIR}/{relative}")
            assert member is not None
            assert member.read() == normalized_source_bytes(SOURCE / relative)
    assert set(validate_archive(archive_path)) == expected


def test_committed_archive_matches_current_canonical_source() -> None:
    """The checked-in build input is fresh; validation never repairs it."""
    assert len(validate_archive(ARCHIVE)) == len(ALLOWLIST)


def test_archive_is_byte_for_byte_reproducible_across_checkout_metadata(tmp_path: Path) -> None:
    """CRLF, filesystem modes, and mtimes do not change normalized output."""
    lf_source = tmp_path / "lf-source"
    crlf_source = tmp_path / "crlf-source"
    shutil.copytree(SOURCE, lf_source)
    shutil.copytree(SOURCE, crlf_source)
    for relative in ALLOWLIST:
        lf_path = lf_source / relative
        crlf_path = crlf_source / relative
        lf_data = normalized_source_bytes(lf_path)
        lf_path.write_bytes(lf_data)
        crlf_path.write_bytes(lf_data.replace(b"\n", b"\r\n"))
        lf_path.chmod(0o644)
        crlf_path.chmod(0o600)
        os.utime(lf_path, (100, 100))
        os.utime(crlf_path, (200, 200))

    first = tmp_path / "lf.tar.gz"
    second = tmp_path / "crlf.tar.gz"
    assert canonical_source_hash(lf_source) == canonical_source_hash(crlf_source)
    assert build_archive(lf_source, first) == build_archive(crlf_source, second)
    assert first.read_bytes() == second.read_bytes()
    for archive_path in (first, second):
        with tarfile.open(archive_path, "r:gz") as archive:
            assert all(
                member.mode == 0o644 and member.mtime == 0 for member in archive.getmembers()
            )


def test_stale_archive_payload_is_rejected(tmp_path: Path) -> None:
    """Validation detects canonical changes without rebuilding the stale archive."""
    source = tmp_path / "provider-source"
    shutil.copytree(SOURCE, source)
    archive_path = tmp_path / "stale.tar.gz"
    build_archive(source, archive_path)
    changed = source / "manifest.json"
    changed.write_bytes(changed.read_bytes() + b" ")
    with pytest.raises(ValueError, match="payload is stale"):
        validate_archive(archive_path, source)


def test_check_command_rejects_stale_canonical_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-only --check path fails on canonical drift instead of regenerating."""
    source = tmp_path / "provider-source"
    shutil.copytree(SOURCE, source)
    stale_archive = tmp_path / "provider-source.tar.gz"
    shutil.copyfile(ARCHIVE, stale_archive)
    changed = source / "manifest.json"
    changed.write_bytes(changed.read_bytes() + b" ")
    before = stale_archive.read_bytes()
    monkeypatch.setattr(package_addon, "SOURCE", source)
    monkeypatch.setattr(package_addon, "ARCHIVE", stale_archive)
    monkeypatch.setattr(sys, "argv", ["package_addon.py", "--check"])
    with pytest.raises(ValueError, match="payload is stale"):
        package_addon.main()
    assert stale_archive.read_bytes() == before


def test_archive_rejects_path_traversal_and_extraneous_members(tmp_path: Path) -> None:
    """Archive validation rejects extra paths before any extraction can occur."""
    unsafe = tmp_path / "unsafe.tar.gz"
    with tarfile.open(unsafe, "w:gz") as archive:
        member = tarfile.TarInfo("../../outside.txt")
        member.size = 0
        archive.addfile(member)
    with pytest.raises(ValueError, match="allowlist"):
        validate_archive(unsafe)


def test_extractor_writes_only_validated_provider_files(tmp_path: Path) -> None:
    """The image extraction helper reproduces the allowlisted regular files."""
    destination = tmp_path / "providers"
    extract_provider(ARCHIVE, destination)
    for relative in ALLOWLIST:
        extracted = destination / PROVIDER_DIR / relative
        assert extracted.is_file()
        assert extracted.read_bytes() == normalized_source_bytes(SOURCE / relative)


def test_extractor_rejects_bad_member_before_writing_anything(tmp_path: Path) -> None:
    """A late invalid member is rejected before the first destination file is created."""
    unsafe = tmp_path / "unsafe.tar.gz"
    with tarfile.open(ARCHIVE, "r:gz") as original, tarfile.open(unsafe, "w:gz") as changed:
        members = original.getmembers()
        for member in members[:-1]:
            stream = original.extractfile(member)
            assert stream is not None
            changed.addfile(member, stream)
        last = members[-1]
        symlink = tarfile.TarInfo(last.name)
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "../../outside"
        changed.addfile(symlink)

    destination = tmp_path / "must-stay-empty"
    with pytest.raises(ValueError, match="Unsafe"):
        extract_provider(unsafe, destination)
    assert not destination.exists()


def test_source_allowlist_excludes_runtime_artifacts() -> None:
    """Only source, manifest, translations, and icon are eligible for packaging."""
    assert not any("__pycache__" in item or item.endswith((".har", ".jsonl")) for item in ALLOWLIST)
    assert not any("session" in item and item != "auth_session.py" for item in ALLOWLIST)
