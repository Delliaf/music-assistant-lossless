"""Build a deterministic, allowlisted Lossless.am provider source archive."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import tarfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "subscription_music_dev"
ADDON = ROOT / "music_assistant_lossless"
ARCHIVE = ADDON / "provider-source.tar.gz"
PROVIDER_DIR = "subscription_music_dev"
ALLOWLIST = (
    "__init__.py",
    "auth_session.py",
    "client.py",
    "credentials.py",
    "icon.svg",
    "library.py",
    "lossless_catalog.py",
    "lossless_stream.py",
    "manifest.json",
    "provider.py",
    "setup_flow.py",
    "source_search.py",
    "strings.json",
    "translations/nl.json",
)


def normalized_source_bytes(path: Path) -> bytes:
    """Read text source with checkout-independent LF line endings."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def canonical_source_hash(source: Path = SOURCE) -> str:
    """Hash the normalized allowlisted canonical provider files with names and contents."""
    digest = hashlib.sha256()
    for relative in ALLOWLIST:
        path = source / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing or unsafe canonical source file: {relative}")
        data = normalized_source_bytes(path)
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def build_archive(source: Path = SOURCE, destination: Path = ARCHIVE) -> str:
    """Write a reproducible gzip tar containing only reviewed provider source files."""
    canonical_source_hash(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with (
        destination.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for relative in ALLOWLIST:
            path = source / relative
            data = normalized_source_bytes(path)
            member = tarfile.TarInfo(f"{PROVIDER_DIR}/{relative}")
            member.size = len(data)
            member.mode = 0o644
            member.mtime = 0
            member.uid = 0
            member.gid = 0
            member.uname = "Delliaf"
            member.gname = "Delliaf"
            archive.addfile(member, io.BytesIO(data))
    return hashlib.sha256(destination.read_bytes()).hexdigest()


def validate_archive(
    archive_path: Path = ARCHIVE,
    source: Path | None = SOURCE,
) -> tuple[str, ...]:
    """Validate archive safety and, by default, canonical normalized payload bytes."""
    expected = {f"{PROVIDER_DIR}/{path}" for path in ALLOWLIST}
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = archive.getmembers()
        names = tuple(member.name for member in members)
        if set(names) != expected or len(names) != len(expected):
            raise ValueError("Provider archive members do not match the allowlist")
        for member in members:
            name = PurePosixPath(member.name)
            if (
                name.is_absolute()
                or ".." in name.parts
                or not member.isfile()
                or member.uid != 0
                or member.gid != 0
                or member.uname != "Delliaf"
                or member.gname != "Delliaf"
                or member.mtime != 0
                or member.mode != 0o644
            ):
                raise ValueError(f"Unsafe or non-deterministic archive member: {member.name}")
            if source is not None:
                relative = member.name.removeprefix(f"{PROVIDER_DIR}/")
                source_path = source / relative
                if not source_path.is_file() or source_path.is_symlink():
                    raise ValueError(f"Missing or unsafe canonical source file: {relative}")
                archived = archive.extractfile(member)
                if archived is None or archived.read() != normalized_source_bytes(source_path):
                    raise ValueError(f"Provider archive payload is stale: {relative}")
    return names


def main() -> None:
    """Generate and validate the add-on's embedded provider archive."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="validate existing archive only")
    args = parser.parse_args()
    if not args.check:
        archive_hash = build_archive()
        print(f"Created {ARCHIVE.relative_to(ROOT)} sha256:{archive_hash}")
    members = validate_archive(ARCHIVE, SOURCE)
    print(f"Validated {len(members)} current allowlisted source files")
    print(f"Canonical source sha256:{canonical_source_hash(SOURCE)}")


if __name__ == "__main__":
    main()
