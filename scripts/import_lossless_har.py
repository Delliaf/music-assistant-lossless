"""
Import Lossless.am session cookies from a locally exported HAR.

Author: Delliaf.
"""

from __future__ import annotations

import argparse
import csv
import http.cookies
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

MAX_HAR_BYTES = 64 * 1024 * 1024
MAX_TOKEN_CHARS = 8_192
MAX_USER_AGENT_CHARS = 512
COOKIE_NAMES = {"jwt_access", "jwt_refresh", "has_session"}
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")


class ImportErrorSafe(Exception):
    """An expected import or output rejection without secret details."""


def _origin_is_lossless(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme.lower() == "https"
            and parsed.hostname is not None
            and parsed.hostname.lower() == "lossless.am"
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


def _capture_time(entry: dict[str, object]) -> datetime:
    value = entry.get("startedDateTime")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return datetime.now(UTC)


def _expired(expires: object, max_age: object, captured: datetime) -> bool:
    if isinstance(max_age, (str, int)) and not isinstance(max_age, bool) and max_age != "":
        try:
            if int(max_age) <= 0:
                return True
        except ValueError:
            pass
    if isinstance(expires, str) and expires:
        try:
            parsed = datetime.fromisoformat(expires)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(expires)
            except ValueError, TypeError, OverflowError:
                return False
        return (
            parsed.replace(tzinfo=UTC) <= captured if parsed.tzinfo is None else parsed <= captured
        )
    return False


def _cookie_map(items: object, *, captured: datetime, response: bool) -> dict[str, str]:
    result: dict[str, str] = {}
    if not isinstance(items, list):
        return result
    for item in items:
        if (
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"] in COOKIE_NAMES
        ):
            domain = item.get("domain", "")
            if response and (
                not isinstance(domain, str) or domain.lower().lstrip(".") not in ("", "lossless.am")
            ):
                continue
            value = item.get("value")
            if isinstance(value, str):
                cleared = response and _expired(item.get("expires"), item.get("maxAge"), captured)
                result[item["name"]] = "" if cleared else value
    return result


def _header_cookies(headers: object, target: str, captured: datetime) -> dict[str, str]:  # noqa: C901, PLR0912
    found: dict[str, str] = {}
    if not isinstance(headers, list):
        return found
    for header in headers:
        if not isinstance(header, dict) or not isinstance(header.get("name"), str):
            continue
        name = header["name"].lower()
        if name != target:
            continue
        raw = header.get("value")
        if not isinstance(raw, str):
            continue
        if target == "cookie":
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw)
            except http.cookies.CookieError:
                continue
            for key, morsel in jar.items():
                if key in COOKIE_NAMES:
                    found[key] = morsel.value
        else:
            # A Set-Cookie header is one cookie, not a comma-joined cookie list.
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw)
            except http.cookies.CookieError:
                continue
            for key, morsel in jar.items():
                if key in COOKIE_NAMES and morsel["domain"].lower().lstrip(".") in (
                    "",
                    "lossless.am",
                ):
                    found[key] = (
                        ""
                        if _expired(morsel["expires"], morsel["max-age"], captured)
                        else morsel.value
                    )
    return found


def _cookies_for(entry: dict[str, object], section: str) -> dict[str, str]:
    parent = entry.get(section)
    if not isinstance(parent, dict):
        return {}
    captured = _capture_time(entry)
    cookies = _cookie_map(parent.get("cookies"), captured=captured, response=section == "response")
    headers = _header_cookies(
        parent.get("headers"), "set-cookie" if section == "response" else "cookie", captured
    )
    cookies.update(headers)
    return cookies


def _user_agent(headers: object) -> object:
    if not isinstance(headers, list):
        return None
    for header in headers:
        if (
            isinstance(header, dict)
            and isinstance(header.get("name"), str)
            and header["name"].lower() == "user-agent"
        ):
            return header.get("value")
    return None


def _valid_pair(cookies: dict[str, str]) -> bool:
    access = cookies.get("jwt_access", "")
    refresh = cookies.get("jwt_refresh", "")
    session = cookies.get("has_session", "1")
    return (
        len(access) <= MAX_TOKEN_CHARS
        and len(refresh) <= MAX_TOKEN_CHARS
        and bool(TOKEN_RE.fullmatch(access))
        and bool(TOKEN_RE.fullmatch(refresh))
        and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,16}", session))
        and session.lower() not in {"false", "0", "null"}
    )


def _validate_bundle(cookies: dict[str, str], user_agent: object) -> dict[str, object]:
    if not _valid_pair(cookies):
        raise ImportErrorSafe("No valid, coherent Lossless.am cookie pair was found.")
    if (
        not isinstance(user_agent, str)
        or not user_agent.strip()
        or len(user_agent) > MAX_USER_AGENT_CHARS
    ):
        raise ImportErrorSafe("A valid User-Agent was not found.")
    if any(ord(char) < 32 or ord(char) > 126 for char in user_agent):
        raise ImportErrorSafe("A valid User-Agent was not found.")
    return {
        "jwt_access": cookies["jwt_access"],
        "jwt_refresh": cookies["jwt_refresh"],
        "has_session": cookies.get("has_session", "1"),
        "user_agent": user_agent,
    }


def extract_bundle(document: object) -> dict[str, object]:  # noqa: C901, PLR0912 - explicit schema, rotation and revocation guards
    """Return a validated bundle from an already parsed HAR document."""
    if not isinstance(document, dict) or not isinstance(document.get("log"), dict):
        raise ImportErrorSafe("HAR is malformed or contains no entries.")
    entries = document["log"].get("entries")
    if not isinstance(entries, list) or not entries:
        raise ImportErrorSafe("HAR is malformed or contains no entries.")

    latest_response: tuple[dict[str, str], object] | None = None
    latest_response_index = -1
    latest_clear = -1
    latest_request: tuple[dict[str, str], object] | None = None
    latest_incomplete = -1
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("request"), dict):
            continue
        request = entry["request"]
        if not _origin_is_lossless(request.get("url")):
            continue
        response = entry.get("response")
        response_cookies = _cookies_for(entry, "response")
        if isinstance(response, dict) and response_cookies:
            if any(
                name in response_cookies and not response_cookies[name] for name in COOKIE_NAMES
            ) or response_cookies.get("has_session", "1").lower() in {"false", "0", "null"}:
                latest_clear = index
            elif _valid_pair(response_cookies):
                ua = _user_agent(request.get("headers"))
                latest_response = (response_cookies, ua)
                latest_response_index = index
            elif {"jwt_access", "jwt_refresh"}.intersection(response_cookies):
                latest_incomplete = index
        request_cookies = _cookies_for(entry, "request")
        if _valid_pair(request_cookies):
            latest_request = (request_cookies, _user_agent(request.get("headers")))

    if latest_clear > latest_response_index:
        raise ImportErrorSafe(
            "The latest Lossless.am response indicates a cleared or logged-out session."
        )
    if latest_incomplete > latest_response_index:
        raise ImportErrorSafe(
            "The latest cookie update is incomplete or redacted; export a fresh capture."
        )
    candidate = latest_response or latest_request
    if candidate is None:
        raise ImportErrorSafe("No valid, coherent Lossless.am cookie pair was found.")
    return _validate_bundle(candidate[0], candidate[1])


def _system_tool(name: str) -> str:
    root = os.environ.get("SYSTEMROOT")
    if not root:
        raise ImportErrorSafe("Could not locate the Windows system tools.")
    return str(Path(root) / "System32" / f"{name}.exe")


def _current_sid() -> str:
    try:
        completed = subprocess.run(  # noqa: S603
            [_system_tool("whoami"), "/user", "/fo", "csv", "/nh"],  # codespell:ignore fo
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        rows = list(csv.reader(io.StringIO(completed.stdout)))
        sid = rows[0][-1] if rows and rows[0] else ""
    except OSError, subprocess.SubprocessError, IndexError, ImportErrorSafe:
        raise ImportErrorSafe("Could not determine the current Windows SID.") from None
    if not sid.startswith("S-"):
        raise ImportErrorSafe("Could not determine the current Windows SID.")
    return sid


def _make_private(path: Path) -> None:
    if os.name == "nt":
        sid = _current_sid()
        try:
            subprocess.run(  # noqa: S603
                [_system_tool("icacls"), str(path), "/reset"],
                check=True,
                capture_output=True,
                timeout=15,
            )
            subprocess.run(  # noqa: S603
                [_system_tool("icacls"), str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
                check=True,
                capture_output=True,
                timeout=15,
            )
        except OSError, subprocess.SubprocessError, ImportErrorSafe:
            raise ImportErrorSafe("Could not secure the temporary output file ACL.") from None
    else:
        path.chmod(0o600)
        if path.stat().st_mode & 0o077:
            raise ImportErrorSafe("Could not restrict temporary output permissions.")


def _validate_destination(output: Path, checkout: Path) -> Path:
    output = output.expanduser().absolute()
    checkout = checkout.resolve()
    try:
        resolved_output = output.resolve(strict=False)
        if resolved_output.is_relative_to(checkout):
            raise ImportErrorSafe("Output must be outside the project checkout.")
    except ValueError:
        raise ImportErrorSafe("Output must be outside the project checkout.") from None
    if output.exists():
        raise ImportErrorSafe("Output already exists; choose a new path.")
    if not output.parent.is_dir():
        raise ImportErrorSafe("Output directory does not exist.")
    return output


def write_private_bundle(output: Path, bundle: Mapping[str, object], checkout: Path) -> None:
    """Create a no-overwrite, private bundle outside the project checkout."""
    output = _validate_destination(output, checkout)
    payload = (json.dumps(dict(bundle), ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    fd, temp_name = tempfile.mkstemp(prefix=".lossless-import-", dir=output.parent)
    temporary = Path(temp_name)
    published = False
    try:
        with os.fdopen(fd, "wb") as stream:
            _make_private(temporary)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, output)
            published = True
        except FileExistsError:
            raise ImportErrorSafe("Output already exists; choose a new path.") from None
        if output.read_bytes() != payload:
            output.unlink(missing_ok=True)
            raise ImportErrorSafe("Output verification failed.")  # noqa: TRY301
        if os.name == "posix":
            directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except ImportErrorSafe:
        if published:
            output.unlink(missing_ok=True)
        raise
    except OSError:
        if published:
            output.unlink(missing_ok=True)
        raise ImportErrorSafe("Could not safely write or verify the output bundle.") from None
    finally:
        temporary.unlink(missing_ok=True)


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ImportErrorSafe("HAR contains duplicate JSON keys.")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ImportErrorSafe("HAR contains a non-finite JSON value.")


def _load_har(path: Path) -> object:
    try:
        size = path.stat().st_size
    except OSError:
        raise ImportErrorSafe("HAR could not be read as valid JSON.") from None
    if size > MAX_HAR_BYTES:
        raise ImportErrorSafe("HAR exceeds the 64 MiB input limit.")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_HAR_BYTES + 1)
        if len(raw) > MAX_HAR_BYTES:
            raise ImportErrorSafe("HAR exceeds the 64 MiB input limit.")  # noqa: TRY301
        return json.loads(raw, object_pairs_hook=_json_object, parse_constant=_reject_constant)
    except ImportErrorSafe:
        raise
    except OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError:
        raise ImportErrorSafe("HAR could not be read as valid JSON.") from None


def main(argv: list[str] | None = None) -> int:
    """Import a local HAR to a new private bundle file."""
    parser = argparse.ArgumentParser(
        description=(
            "Import Lossless.am cookies from your own local HAR. HttpOnly cookies cannot be "
            "exported by document.cookie; export a HAR locally with sensitive headers included. "
            "Never upload or commit that HAR or the resulting credential bundle."
        )
    )
    parser.add_argument("har", type=Path, help="locally saved HAR file (never uploaded)")
    parser.add_argument(
        "--output", required=True, type=Path, help="new bundle path outside this checkout"
    )
    args = parser.parse_args(argv)
    try:
        bundle = extract_bundle(_load_har(args.har))
        write_private_bundle(args.output, bundle, Path(__file__).resolve().parents[1])
    except ImportErrorSafe as exc:
        print(f"Import refused: {exc}", file=sys.stderr)
        return 2
    print("Imported Lossless.am session bundle; credential values were not displayed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
