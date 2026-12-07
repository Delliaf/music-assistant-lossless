"""Authenticated, throttled HTTP client for Lossless.am metadata and stream details."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urljoin
from weakref import WeakValueDictionary

import aiohttp

if TYPE_CHECKING:
    from uuid import UUID

    from .auth_session import AuthSession
    from .source_search import SourceMode, SourceSearch

_MAX_JSON_BYTES = 2 * 1024 * 1024
_MAX_CACHE_ENTRIES = 128
_CACHE_TTL = 300.0
_DEFAULT_COOLDOWN = 60.0
_REFRESH_PATH = "/api/auth/refresh"
_AUTH_FAILURE_COOLDOWN = 300.0
_DEVICE_LABEL = "Music Assistant (Lossless.am)"
_DEVICE_PLATFORM = "Music Assistant"
_DEVICE_FIELDS = ("label", "platform", "stream_codec_wifi", "stream_codec_cellular")

type _Payload = dict[str, Any]
type _CacheKey = tuple[str, str]


class NativeQuality(StrEnum):
    """The service's preference values, not promises about the returned codec."""

    MAXIMUM = "mqa"
    LOSSLESS = "flac"
    MP3 = "mp3"


class LosslessError(Exception):
    """A safe, non-sensitive Lossless.am request error."""

    def __init__(
        self,
        message: str = "Lossless.am request failed",
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        """
        Initialize an error with safe status metadata.

        :param message: Non-sensitive error text.
        :param status: HTTP status code, if a response was received.
        :param retry_after: Parsed delay from a rate-limit response.
        """
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _PendingRequest:
    def __init__(self, task: asyncio.Task[_Payload]) -> None:
        self.task = task
        self.waiters = 0
        self.stopping = False

    def stop(self) -> None:
        if not self.stopping and not self.task.done():
            self.stopping = True
            self.task.cancel()


class _AccountRequests:
    def __init__(self) -> None:
        self.http_lock = asyncio.Lock()
        self.source_lock = asyncio.Lock()
        self.last_request = 0.0
        self.cooldown = 0.0


_ACCOUNTS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, int], _AccountRequests] = (
    WeakValueDictionary()
)


class LosslessClient:
    """
    Make authenticated and paced requests to the Lossless.am API.

    :param session: The caller-owned aiohttp session.
    :param access_token: The access token sent as a per-request cookie.
    :param user_agent: The explicit User-Agent required by the service.
    :param has_session: The session marker sent alongside the access token.
    :param base_url: Lossless.am origin, optionally replaced by a local test server.
    :param request_interval: Minimum seconds between requests made by this client.
    :param auth_session: Optional private store for refreshing and persisting this seed session.
    """

    def __init__(  # noqa: PLR0913 - this signature is part of the public client contract
        self,
        session: aiohttp.ClientSession,
        *,
        access_token: str,
        user_agent: str,
        has_session: str = "1",
        base_url: str = "https://lossless.am",
        request_interval: float = 1.0,
        auth_session: AuthSession | None = None,
    ) -> None:
        """
        Initialize an isolated client state over a caller-owned session.

        :param session: The aiohttp session used for requests.
        :param access_token: Access token sent per request.
        :param user_agent: Explicit User-Agent header value.
        :param has_session: Session marker cookie value.
        :param base_url: Lossless.am origin.
        :param request_interval: Minimum interval between requests.
        :param auth_session: Optional store; requires an isolated, disabled cookie jar.
        """
        self._session = session
        if auth_session is not None and not isinstance(session.cookie_jar, aiohttp.DummyCookieJar):
            raise ValueError("Lossless.am refresh requires an isolated HTTP cookie jar")
        self._auth_session = auth_session
        self._access_token = _header_value(access_token)
        self._user_agent = _header_value(user_agent)
        self._has_session = _header_value(has_session)
        self._base_url = base_url.rstrip("/") + "/"
        if not math.isfinite(request_interval) or request_interval < 0:
            raise ValueError("request_interval must be finite and non-negative")
        self._request_interval = request_interval
        self._pacing = _AccountRequests()
        self._source_search: SourceSearch | None = None
        self._draining = False
        self._refresh_closed = False
        self._refresh_tasks: set[asyncio.Task[float]] = set()
        self._cache: OrderedDict[_CacheKey, tuple[float, _Payload]] = OrderedDict()
        self._pending: dict[_CacheKey, _PendingRequest] = {}

    async def validate(self) -> int:
        """Validate the account and attach the shared per-account pacing and source locks."""
        account_id, _ = await self._read_account()
        key = (asyncio.get_running_loop(), account_id)
        pacing = _ACCOUNTS.get(key)
        if pacing is None:
            _ACCOUNTS[key] = self._pacing
        else:
            pacing.last_request = max(pacing.last_request, self._pacing.last_request)
            pacing.cooldown = max(pacing.cooldown, self._pacing.cooldown)
            self._pacing = pacing
        return account_id

    @property
    def source_lock(self) -> asyncio.Lock:
        """Return the account's lock for the entire temporary preference transaction."""
        return self._pacing.source_lock

    async def enable_source_search(self, search: SourceSearch) -> None:
        """Recover a previous transaction before enabling explicit source selection."""
        await search.recover()
        self._source_search = search

    async def _read_account(self) -> tuple[int, bool]:
        payload = await self.get_json("/api/me")
        user = _require_object(payload.get("user"))
        account: object = user.get("id")
        preference: object = user.get("alternative_search")
        if (
            payload.get("error")
            or type(account) is not int
            or account <= 0
            or not isinstance(preference, bool)
        ):
            raise LosslessError("Invalid Lossless.am account response")
        return account, preference

    async def read_search_preference(self, account_id: int) -> bool:
        """Read the exact preference uncached and reject a changed account identity."""
        actual, preference = await self._read_account()
        if actual != account_id:
            raise LosslessError("Lossless.am account identity changed during search")
        return preference

    async def write_search_preference(self, *, alternative: bool) -> None:
        """Write only the verified search field; its effect is checked separately."""
        response = await self._request(
            "PATCH", "/api/me/settings", json_body={"alternative_search": alternative}
        )
        try:
            if response.status >= 300:
                await self._check_status(response)
        finally:
            response.close()

    async def search_current(self, query: str) -> _Payload:
        """Search the current account catalogue without a cache or an invented override."""
        return _require_object(
            await self._request_json("POST", "/api/search", json_body={"query": query})
        )

    async def search(self, query: str, mode: SourceMode | None = None) -> dict[str, Any]:
        """Search the catalogue and return a bounded-cache metadata response."""
        if not isinstance(query, str):
            raise LosslessError("Invalid search query")
        if mode is not None:
            search = self._source_search
            if search is None:
                raise LosslessError("Lossless.am source search is not initialized")
            return await self._coalesce(
                (f"search:{mode.value}", query), lambda: search.search(query, mode)
            )
        return await self._cached_request(("search", query), "POST", "/api/search", query=query)

    async def get_discovery(self, section: str) -> dict[str, Any]:
        """Read a confirmed discovery snapshot for the website's current account source."""
        if section not in {"new", "popular"}:
            raise ValueError("Unknown Lossless.am discovery section")

        async def fetch() -> _Payload:
            async def read() -> _Payload:
                return await self.get_json(f"/api/{section}")

            if self._source_search is not None:
                return await self._source_search.read_current(read)
            async with self.source_lock:
                return await read()

        return await self._coalesce(("discovery", section), fetch)

    async def get_library(self) -> dict[str, Any]:
        """Read the account's aggregated saved albums, artists, and playlists."""
        return await self._cached_request(("collection", "library"), "GET", "/api/me/library")

    async def get_liked_tracks(self) -> dict[str, Any]:
        """Read the account's liked-track collection."""
        return await self._cached_request(
            ("collection", "liked-tracks"), "GET", "/api/me/playlists/liked"
        )

    async def get_user_playlist(self, playlist_id: str) -> dict[str, Any]:
        """
        Read an owned playlist by its exact ID.

        :param playlist_id: Literal playlist ID, preserved as a string.
        """
        playlist_id = _query_value(playlist_id)
        if not playlist_id.strip() or playlist_id.strip() in (".", ".."):
            raise LosslessError("Invalid playlist ID")
        path = f"/api/me/playlists/{quote(playlist_id, safe='')}"
        return await self._cached_request(("collection:user-playlist", playlist_id), "GET", path)

    async def get_catalog_playlist(self, source: str, item_id: str) -> dict[str, Any]:
        """
        Read a catalog playlist from the confirmed source-qualified detail route.

        :param source: Exact catalog source identifier.
        :param item_id: Literal catalog playlist ID.
        """
        return await self._get_detail("playlist", source, item_id)

    def invalidate_collection_cache(self) -> None:
        """Evict personal collection snapshots without clearing other metadata caches."""
        for key in list(self._cache):
            if key[0].startswith("collection") or key[0].startswith("/api/playlist/"):
                del self._cache[key]

    async def get_track(self, source: str, item_id: str) -> dict[str, Any]:
        """Fetch track metadata, preserving the literal ID in the quoted path."""
        return await self._get_detail("track", source, item_id)

    async def get_album(self, source: str, item_id: str) -> dict[str, Any]:
        """Fetch an album and its track list from the specified source."""
        return await self._get_detail("album", source, item_id)

    async def get_artist(self, source: str, item_id: str) -> dict[str, Any]:
        """Fetch artist details with the observed paged response shape in one request."""
        return await self._get_detail("artist", source, item_id)

    async def _get_detail(self, kind: str, source: str, item_id: str) -> _Payload:
        source = _query_value(source)
        item_id = _query_value(item_id)
        if not item_id.strip() or item_id in (".", ".."):
            raise LosslessError("Invalid detail ID")
        path = f"/api/{kind}/{quote(item_id, safe='')}"
        params = {"source": source}
        if kind == "artist":
            params["paged"] = "1"
        return await self._cached_request((path, source), "GET", path, params=params)

    async def _cached_request(
        self,
        key: _CacheKey,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        query: str | None = None,
    ) -> _Payload:
        async def fetch() -> _Payload:
            return _require_object(
                await self._request_json(
                    method,
                    path,
                    params=params,
                    json_body=None if query is None else {"query": query},
                )
            )

        return await self._coalesce(key, fetch)

    async def _coalesce(self, key: _CacheKey, fetch: Callable[[], Awaitable[_Payload]]) -> _Payload:
        while True:
            if self._draining:
                raise LosslessError("Lossless.am client is shutting down")
            cached = self._cache_get(key)
            if cached is not None:
                return cached
            pending = self._pending.get(key)
            if pending is None or not pending.stopping:
                break
            await _wait_requests([pending.task])

        async def cache_result() -> _Payload:
            result = await fetch()
            self._cache_put(key, result)
            return result

        if pending is None:
            pending = self._pending[key] = _PendingRequest(asyncio.create_task(cache_result()))
            pending.task.add_done_callback(lambda task: self._request_done(key, task))
        pending.waiters += 1
        try:
            return deepcopy(await asyncio.shield(pending.task))
        finally:
            pending.waiters -= 1
            if not pending.waiters:
                pending.stop()
                await _wait_requests([pending.task])

    def _request_done(self, key: _CacheKey, task: asyncio.Task[_Payload]) -> None:
        del self._pending[key]
        if not task.cancelled():
            task.exception()

    async def drain(self) -> None:
        """Cancel outstanding cache fills, letting transactions restore before HTTP closes."""
        self._draining = True
        pending = list(self._pending.values())
        for request in pending:
            request.stop()
        try:
            await _wait_requests([request.task for request in pending])
        finally:
            self._refresh_closed = True
            await _wait_requests(list(self._refresh_tasks))

    async def configure_device(self, device_id: UUID, quality: NativeQuality) -> None:
        """Apply this instance's preferences only when absent or changed, then verify them."""
        path = f"/api/devices/{device_id}"
        expected = {
            "label": _DEVICE_LABEL,
            "platform": _DEVICE_PLATFORM,
            "stream_codec_wifi": quality.value,
            "stream_codec_cellular": quality.value,
        }
        if await self._owned_device(device_id) == expected:
            return
        updated = _device_fields(
            await self._request_json("PUT", path, json_body=expected), device_id
        )
        confirmed = await self._owned_device(device_id)
        if updated != expected or confirmed != expected:
            raise LosslessError("Lossless.am did not confirm the device quality preference")

    async def remove_device(self, device_id: UUID) -> None:
        """Remove only an owned device, and confirm its saved settings are gone."""
        if await self._owned_device(device_id) is None:
            return
        response = await self._request("DELETE", f"/api/devices/{device_id}")
        try:
            if response.status >= 300:
                await self._check_status(response)
        finally:
            response.close()
        if await self._owned_device(device_id) is not None:
            raise LosslessError("Lossless.am did not confirm the device removal")

    async def _owned_device(self, device_id: UUID) -> dict[str, str | None] | None:
        try:
            payload = await self.get_json(f"/api/devices/{device_id}")
        except LosslessError as error:
            if error.status == 404:
                return None
            raise
        fields = _device_fields(payload, device_id)
        if all(value is None for value in fields.values()):
            return None
        if fields["label"] != _DEVICE_LABEL or fields["platform"] != _DEVICE_PLATFORM:
            raise LosslessError(
                "Refusing to modify a Lossless.am device not owned by this provider"
            )
        return fields

    async def stream_details(
        self, source: str, item_id: str, *, device_id: UUID
    ) -> tuple[str, dict[str, str]]:
        """Mint a stream token and probe at most 64 bytes without retaining audio."""
        source = _query_value(source)
        item_id = _query_value(item_id)
        token_payload = await self._request_json("POST", "/api/stream/token", json_body={})
        token = _extract_token(token_payload)
        path = "/api/stream/track"
        params = {
            "id": item_id,
            "source": source,
            "_net": "wifi",
            "_token": token,
            "_did": str(device_id),
        }
        headers = {"Range": "bytes=0-63", "Cookie": "", "Cache-Control": "no-cache, no-store"}
        response = await self._request("GET", path, params=params, headers=headers)
        url = str(response.url)
        response_headers = _safe_response_headers(response.headers)
        try:
            if response.status >= 300:
                await self._check_status(response)
            await _read_limited(response, 64)
            return url, response_headers
        finally:
            response.close()

    async def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        """
        Request a JSON object from a relative API path.

        :param path: Relative service API path.
        :param params: Optional query parameters.
        """
        safe_path = _api_path(path)
        safe_params = (
            None if params is None else {str(k): _query_value(v) for k, v in params.items()}
        )
        payload = await self._request_json("GET", safe_path, params=safe_params)
        return _require_object(payload)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        response = await self._request(method, path, params=params, json_body=json_body)
        try:
            if response.status >= 300:
                await self._check_status(response)
            raw = await _read_limited(response, _MAX_JSON_BYTES)
            try:
                return json.loads(raw)
            except json.JSONDecodeError, UnicodeDecodeError, RecursionError:
                raise LosslessError("Invalid JSON response", status=response.status) from None
        finally:
            response.close()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> aiohttp.ClientResponse:
        auth = self._auth_session
        access = self._access_token if auth is None else auth.access_token
        request_headers = dict(headers or {})
        has_cookie_override = any(key.lower() == "cookie" for key in request_headers)
        if not has_cookie_override:
            request_headers["Cookie"] = self._access_cookie(access)
        response = await self._send(
            method, path, params=params, headers=request_headers, json_body=json_body
        )
        if (
            response.status != 401
            or auth is None
            or not auth.can_refresh
            or has_cookie_override
            or self._refresh_closed
            or path == _REFRESH_PATH
            or not path.startswith("/api/")
        ):
            return response

        response.close()
        task = asyncio.create_task(auth.refresh_after(access, self._exchange_refresh))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)
        try:
            remaining = await asyncio.shield(task)
        except asyncio.CancelledError:
            await _wait_requests([task])
            raise
        except ValueError:
            raise LosslessError(
                "Could not verify or store the refreshed Lossless.am session"
            ) from None
        if remaining > 0:
            raise LosslessError(
                "Lossless.am session refresh is cooling down", retry_after=remaining
            )

        access = auth.access_token
        request_headers["Cookie"] = self._access_cookie(access)
        response = await self._send(
            method, path, params=params, headers=request_headers, json_body=json_body
        )
        if response.status == 401:
            auth.defer_refresh(_AUTH_FAILURE_COOLDOWN, access=access)
        return response

    def _access_cookie(self, access: str) -> str:
        return f"jwt_access={access}; has_session={self._has_session}"

    async def _exchange_refresh(self, refresh: str) -> tuple[str, str]:
        try:
            response = await self._send(
                "POST", _REFRESH_PATH, headers={"Cookie": f"jwt_refresh={refresh}"}, json_body={}
            )
            try:
                if response.status >= 300:
                    await self._check_status(response)
                return _refresh_tokens(response)
            finally:
                response.close()
        except LosslessError as error:
            auth = self._auth_session
            if auth is not None:
                if error.status in (401, 403, 451):
                    auth.defer_refresh(_AUTH_FAILURE_COOLDOWN)
                elif error.retry_after is not None:
                    auth.defer_refresh(error.retry_after)
            raise

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> aiohttp.ClientResponse:
        url = urljoin(self._base_url, _api_path(path))
        request_headers = {"Accept": "application/json", "User-Agent": self._user_agent}
        request_headers.update({_header_value(k): _header_value(v) for k, v in headers.items()})

        pacing = self._pacing
        async with pacing.http_lock:
            now = time.monotonic()
            if now < pacing.cooldown:
                remaining = pacing.cooldown - now
                raise LosslessError("Service rate limit active", status=429, retry_after=remaining)
            delay = self._request_interval - (now - pacing.last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            pacing.last_request = time.monotonic()
            try:
                response = await self._session.request(
                    method,
                    url,
                    params=params,
                    headers=request_headers,
                    json=json_body,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=20, connect=5, sock_read=10),
                )
            except asyncio.CancelledError:
                raise
            except aiohttp.ClientError, TimeoutError:
                raise LosslessError from None
            if response.status == 429:
                retry_after = _retry_after(response.headers.get("Retry-After"))
                pacing.cooldown = max(
                    pacing.cooldown,
                    time.monotonic()
                    + (retry_after if retry_after is not None else _DEFAULT_COOLDOWN),
                )
            return response

    async def _check_status(self, response: aiohttp.ClientResponse) -> None:
        status = response.status
        retry_after = _retry_after(response.headers.get("Retry-After")) if status == 429 else None
        if status == 429 and retry_after is None:
            retry_after = _DEFAULT_COOLDOWN
        raise LosslessError(status=status, retry_after=retry_after)

    def _cache_get(self, key: _CacheKey) -> _Payload | None:
        item = self._cache.get(key)
        if item is None:
            return None
        expires, value = item
        if expires <= time.monotonic():
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return deepcopy(value)

    def _cache_put(self, key: _CacheKey, value: _Payload) -> None:
        self._cache[key] = (time.monotonic() + _CACHE_TTL, value)
        self._cache.move_to_end(key)
        while len(self._cache) > _MAX_CACHE_ENTRIES:
            self._cache.popitem(last=False)


async def _wait_requests[T](tasks: list[asyncio.Task[T]]) -> None:
    if not tasks:
        return
    barrier = asyncio.gather(*tasks, return_exceptions=True)
    cancelled = False
    while not barrier.done():
        try:
            await asyncio.shield(barrier)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


def _header_value(value: str) -> str:
    if not isinstance(value, str) or "\r" in value or "\n" in value:
        raise ValueError("Invalid header value")
    return value


def _query_value(value: str) -> str:
    if not isinstance(value, str) or "\r" in value or "\n" in value:
        raise LosslessError("Invalid request value")
    return value


def _api_path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise LosslessError("Invalid API path")
    if "\r" in path or "\n" in path or "#" in path:
        raise LosslessError("Invalid API path")
    return path


def _require_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise LosslessError("Invalid JSON response")
    return payload


def _device_fields(payload: object, device_id: UUID) -> dict[str, str | None]:
    envelope = _require_object(payload)
    device = _require_object(envelope.get("device"))
    if envelope.get("error") or device.get("device_id") != str(device_id):
        raise LosslessError("Invalid Lossless.am device identity")
    fields: dict[str, str | None] = {}
    for key in _DEVICE_FIELDS:
        value: object = device.get(key)
        if key not in device or (value is not None and not isinstance(value, str)):
            raise LosslessError("Invalid Lossless.am device settings")
        fields[key] = value
    return fields


def _extract_token(payload: Any) -> str:
    token = payload.get("stream_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
        raise LosslessError("Invalid stream token response")
    return token


def _refresh_tokens(response: aiohttp.ClientResponse) -> tuple[str, str]:
    tokens: dict[str, str] = {}
    try:
        for header in response.headers.getall("Set-Cookie", ()):
            name = header.split("=", 1)[0].strip()
            if name not in ("jwt_access", "jwt_refresh"):
                continue
            _read_refresh_cookie(tokens, header, name)
        return tokens["jwt_access"], tokens["jwt_refresh"]
    except CookieError, KeyError, ValueError, OverflowError:
        raise ValueError("Invalid Lossless.am refresh cookies") from None


def _read_refresh_cookie(tokens: dict[str, str], header: str, name: str) -> None:
    parsed = SimpleCookie(header)
    cookie = parsed.get(name)
    if cookie is None or len(parsed) != 1 or name in tokens:
        raise ValueError
    if cookie["max-age"]:
        if int(cookie["max-age"]) <= 0:
            raise ValueError
    elif cookie["expires"]:
        expires = parsedate_to_datetime(cookie["expires"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC):
            raise ValueError
    tokens[name] = cookie.value


async def _read_limited(response: aiohttp.ClientResponse, limit: int) -> bytes:
    """Hide transport exceptions that may embed private request addresses."""
    try:
        return await _read_body(response, limit)
    except aiohttp.ClientError, TimeoutError:
        raise LosslessError("Incomplete response", status=response.status) from None


async def _read_body(response: aiohttp.ClientResponse, limit: int) -> bytes:
    if response.content_length is not None and response.content_length > limit:
        raise LosslessError("Response exceeds size limit", status=response.status)
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.content.iter_chunked(min(64 * 1024, limit + 1)):
        total += len(chunk)
        if total > limit:
            raise LosslessError("Response exceeds size limit", status=response.status)
        chunks.append(chunk)
    return b"".join(chunks)


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            seconds = (retry_at - datetime.now(UTC)).total_seconds()
        except TypeError, ValueError, OverflowError:
            return None
    if not math.isfinite(seconds):
        return None
    if seconds < 0:
        return 0.0
    return seconds


def _safe_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    blocked = {"set-cookie", "set-cookie2", "location", "authorization", "cookie"}
    safe: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in blocked or "\r" in key or "\n" in key or "\r" in value or "\n" in value:
            continue
        safe[key] = value
    return safe
