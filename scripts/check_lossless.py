"""Check owner-authorized Lossless.am API access without printing account data."""

from __future__ import annotations

import argparse
import json
import os
import stat
import time
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, OpenerDirector, ProxyHandler, Request, build_opener

BASE_URL = "https://lossless.am"
MAX_RESPONSE = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    """Never forward session cookies to a redirect target."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        """Leave redirects as HTTP errors for the caller."""


def read_private_json(path: Path) -> dict[str, object]:
    """Read an existing private file without following its final symlink."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
            raise ValueError("Invalid private configuration file")
        if os.name == "posix" and (
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("Private configuration must be owner-only")
        value = json.load(file)
    if not isinstance(value, dict):
        raise TypeError("Expected a JSON configuration object")
    return cast("dict[str, object]", value)


def safe_header(value: object) -> str:
    """Reject values that could inject additional HTTP headers."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("Invalid HTTP header value")
    if any(ord(char) < 32 or ord(char) > 126 for char in value):
        raise ValueError("Invalid HTTP header characters")
    return value


def response_summary(raw: bytes, content_type: str, path: str) -> dict[str, object]:
    """Return only nonpersonal schema evidence, never the API response itself."""
    if content_type != "application/json" or len(raw) > MAX_RESPONSE:
        raise ValueError("Unexpected response representation")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise TypeError("Unexpected JSON response shape")
    if path == "/api/auth/telegram/status":
        return {"schema_ok": isinstance(value.get("linked"), bool)}
    if path == "/api/me":
        return {"schema_ok": isinstance(value.get("user"), dict)}
    tracks = value.get("tracks")
    if isinstance(tracks, list):
        return {"schema_ok": True, "track_count": len(tracks)}
    return {"schema_ok": False}


def check_request(opener: OpenerDirector, request: Request, path: str) -> bool:
    """Perform one bounded request, exposing only status and schema evidence."""
    result: dict[str, object] = {"method": request.get_method(), "path": path}
    try:
        with opener.open(request, timeout=10) as response:
            result["HTTP"] = response.status
            result.update(
                response_summary(
                    response.read(MAX_RESPONSE + 1), response.headers.get_content_type(), path
                )
            )
    except HTTPError as error:
        result["HTTP"] = error.code
    except URLError, TimeoutError, ValueError, TypeError:
        result["error"] = "transport_or_schema"
    print(json.dumps(result), flush=True)
    return result.get("HTTP") == 200 and result.get("schema_ok") is True


def main() -> int:
    """Read private credentials and perform a small sequential access check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-file", type=Path, required=True)
    parser.add_argument("--client-config", type=Path, required=True)
    args = parser.parse_args()
    session = read_private_json(args.session_file)
    settings = read_private_json(args.client_config)
    access = safe_header(session.get("jwt_access"))
    marker = safe_header(session.get("has_session"))
    if ";" in access or ";" in marker:
        raise ValueError("Invalid session cookie value")
    user_agent = safe_header(settings.get("user_agent"))
    opener = build_opener(ProxyHandler({}), NoRedirect())
    headers = {
        "Accept": "application/json",
        "User-Agent": user_agent,
        "Cookie": f"jwt_access={access}; has_session={marker}",
    }
    cases = (
        ("GET", "/api/auth/telegram/status", None),
        ("GET", "/api/me", None),
        ("POST", "/api/search", {"query": "Дима Билан Молния"}),
    )
    for index, (method, path, payload) in enumerate(cases):
        if index:
            time.sleep(1)
        body = json.dumps(payload).encode() if payload is not None else None
        req_headers = dict(headers)
        if body is not None:
            req_headers["Content-Type"] = "application/json"
        # Both the origin and all paths are fixed above; arbitrary URL schemes are excluded.
        request = Request(  # noqa: S310
            BASE_URL + path, headers=req_headers, data=body, method=method
        )
        if not check_request(opener, request, path):
            return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except OSError, ValueError, TypeError:
        raise SystemExit("Configuration unavailable or invalid; no credentials printed") from None
