"""Strict parsers for read-only personal-library API envelopes."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any


class LibraryError(ValueError):
    """A safe, static personal-library contract validation error."""


_INCOMPLETE_MARKERS = (
    "incomplete",
    "partial",
    "has_more",
    "hasMore",
    "has_more_items",
    "hasMoreItems",
    "has_next_page",
    "hasNextPage",
    "next",
    "next_page",
    "nextPage",
    "next_page_token",
    "nextPageToken",
    "next_cursor",
    "nextCursor",
    "next_offset",
    "nextOffset",
    "cursor",
    "page",
    "offset",
    "limit",
    "pagination",
)


def unwrap_saved(payload: object, field: str) -> list[dict[str, Any]]:
    """
    Validate and unwrap saved-item wrappers without reordering or deduplicating them.

    :param payload: Complete API response envelope.
    :param field: Required envelope field containing saved wrappers.
    :raises LibraryError: If the envelope or any saved wrapper is malformed.
    """
    envelope = _envelope(payload)
    if not isinstance(field, str) or not field or field not in envelope:
        raise LibraryError("Invalid personal library envelope")
    if not _is_complete(envelope):
        raise LibraryError("Incomplete personal library response")
    rows = envelope[field]
    if not isinstance(rows, list):
        raise LibraryError("Invalid personal library items")

    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("external")) is not bool:
            raise LibraryError("Invalid saved item wrapper")
        item = row.get("item")
        if not isinstance(item, dict) or not _valid_identifier(item.get("id")):
            raise LibraryError("Invalid saved item metadata")
        source = item.get("source")
        if not isinstance(source, str) or not source.strip():
            raise LibraryError("Invalid saved item metadata")
        result.append(deepcopy(item))
    return result


def parse_owned_playlists(payload: object, field: str = "user_playlists") -> list[dict[str, Any]]:
    """
    Validate owned-playlist descriptors and remove personal author identity.

    :param payload: Complete API response envelope.
    :param field: Required envelope field containing playlist descriptors.
    :raises LibraryError: If the envelope or any descriptor is malformed.
    """
    envelope = _envelope(payload)
    if not isinstance(field, str) or not field or field not in envelope:
        raise LibraryError("Invalid owned playlist envelope")
    if not _is_complete(envelope):
        raise LibraryError("Incomplete owned playlist response")
    rows = envelope[field]
    if not isinstance(rows, list):
        raise LibraryError("Invalid owned playlist items")

    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise LibraryError("Invalid owned playlist descriptor")
        if not _valid_identifier(row.get("id")):
            raise LibraryError("Invalid owned playlist descriptor")
        title = row.get("title")
        if not isinstance(title, str) or not title.strip():
            raise LibraryError("Invalid owned playlist descriptor")
        for count_key in ("number_of_tracks", "track_count"):
            if count_key in row and (type(row[count_key]) is not int or row[count_key] < 0):
                raise LibraryError("Invalid owned playlist descriptor")
        sanitized = deepcopy(row)
        sanitized.pop("author", None)
        result.append(sanitized)
    return result


def _envelope(payload: object) -> Mapping[str, Any]:
    if not isinstance(payload, dict):
        raise LibraryError("Invalid personal library envelope")
    return payload


def _is_complete(envelope: Mapping[str, Any]) -> bool:
    error = envelope.get("error")
    if error not in (None, False, "", 0):
        return False
    for marker in _INCOMPLETE_MARKERS:
        value = envelope.get(marker)
        if value not in (None, False, "", 0, [], {}):
            return False
    return True


def _valid_identifier(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return type(value) is int and value >= 0
