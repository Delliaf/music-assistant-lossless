"""Safely unpack the build-time Lossless.am provider source archive."""

from __future__ import annotations

import argparse
import tarfile
from pathlib import Path, PurePosixPath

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
EXPECTED_NAMES = {f"{PROVIDER_DIR}/{relative}" for relative in ALLOWLIST}


def read_validated_members(archive_path: Path) -> list[tuple[str, bytes]]:
    """Validate every member and payload before returning any content for writing."""
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]
        if len(names) != len(EXPECTED_NAMES) or set(names) != EXPECTED_NAMES:
            raise ValueError("Archive names or duplicate-member count do not match allowlist")

        for member in members:
            path = PurePosixPath(member.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in member.name
                or not member.isfile()
                or member.uid != 0
                or member.gid != 0
                or member.uname != "Delliaf"
                or member.gname != "Delliaf"
                or member.mtime != 0
                or member.mode != 0o644
                or member.pax_headers
            ):
                raise ValueError(f"Unsafe or non-deterministic archive member: {member.name}")

        payloads: list[tuple[str, bytes]] = []
        for member in members:
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError(f"Missing regular-file payload: {member.name}")
            content = stream.read()
            if len(content) != member.size:
                raise ValueError(f"Truncated archive payload: {member.name}")
            payloads.append((member.name.removeprefix(f"{PROVIDER_DIR}/"), content))
        return payloads


def extract_provider(archive_path: Path, destination: Path) -> None:
    """Create only validated regular files below the provider destination."""
    payloads = read_validated_members(archive_path)
    destination.mkdir(parents=True, exist_ok=True)
    for relative, content in payloads:
        target = destination / PROVIDER_DIR / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)


def main() -> None:
    """Extract a validated archive to the explicit destination directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    extract_provider(args.archive, args.destination)


if __name__ == "__main__":
    main()
