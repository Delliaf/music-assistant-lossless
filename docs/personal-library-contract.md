# Personal library read-only contract

## Evidence and scope

The frontend call-site evidence is pinned to the anonymous public build inspected on 2026-12-07:

- App shell: `https://lossless.am/app`, build `94facfc2f582996935a08d02`.
- App call sites: `https://lossless.am/_astro/AppInner.BCFLqByS.js`, SHA-256 `2112cebf6d51b138520775575dced5323e29242fc5a03b6ab70a93dbe29870e5`.
- Imported shared API functions: `https://lossless.am/_astro/AuthCheckbox.DXCOnY4j.js`, SHA-256 `6a4076424537cdee30d3e83edac7d02adf310b52fdc493399ba193052c276048` (423,474 bytes). The shared module defines the catalog-playlist detail URL; the app bundle imports and calls those shared functions.

Read-only endpoint shapes below were separately confirmed by the parent against the permitted live API verification. No credentials, account identifiers, personal author data, preview/audio URLs, or audio payloads are included here. Examples and names are synthetic. This contract does not add account mutations or playlist editing.

## Confirmed GET contracts

- `GET /api/me/library` returns an object with `albums`, `artists`, `playlists`, and `user_playlists` arrays. The observed library had empty saved-album and saved-artist arrays; nonempty saved album/artist wrapper rows are not confirmed. Frontend `gs()` supports hydration of wrappers. The library's `playlists` rows were observed as `{external: bool, item: {id, title, artist, description, picture, release, number_of_tracks, source}, added_at}`. IDs and `source` form the item identity and are preserved exactly.
- `GET /api/me/playlists/liked` returns `{tracks: [...]}`. A liked-track row is `{external: bool, item: <full catalogue track row>, added_at}`. The full track row has its normal catalogue metadata (including `id`, `title`, `artists`, `album`, `duration`, and `source`). Preserve input order and duplicates; do not identify tracks by title.
- `GET /api/me/playlists` returns `{playlists: [...]}` with owned-playlist descriptors. A descriptor includes `id`, `title`, `description`, `picture`, `number_of_tracks`, `created_at`, `updated_at`, and `author`; the parser deliberately removes `author` and its identity data.
- `GET /api/me/playlists/{playlist_id}` returns `{playlist: {...}, tracks: [...]}`. The observed playlist detail has `id`, `title`, `description`, `picture`, `number_of_tracks`, `author`, `created_at`, and `updated_at`; the observed playlist had no track rows. Do not copy author identity into a public MA descriptor.
- The shared frontend function `zc` constructs `/api/playlist/{id}?source={source}` and `jc()` performs the GET. Live verification confirmed the catalog response as `{playlist: {id, title, artist, description, picture, release, number_of_tracks, source}, tracks: [full normal track rows]}`. The detail method uses the existing `_get_detail("playlist", source, item_id)` path. Preserve the exact source plus ID pair.

The frontend calls these read paths without read-pagination arguments. That is evidence about the inspected client, not proof the backend has no pagination limits. The parser fails closed on explicit error/incomplete/pagination markers and never slices a response to make it appear complete.

## Client interface

The read methods are async and return the validated JSON object unchanged:

```python
client.get_library() -> dict[str, Any]
client.get_liked_tracks() -> dict[str, Any]
client.get_user_playlist(playlist_id: str) -> dict[str, Any]
client.get_catalog_playlist(source: str, item_id: str) -> dict[str, Any]
client.invalidate_collection_cache() -> None
```

The three collection list reads use the existing bounded cache/coalescer (300-second TTL, 128-entry limit) and HTTP pacing. Owned-playlist IDs are quoted as path segments without converting strings such as `"0007"`; blank, `.` and `..` IDs are rejected before HTTP. Catalog playlist detail uses the existing source-qualified detail cache and quoting.

`invalidate_collection_cache()` is synchronous. It evicts cached library, liked-track, owned-playlist, and catalog-playlist snapshots only; it retains search, device, track, album, and artist cache entries. Native integration may call it once per manual sync to request a fresh collection view. It does not write to the service.

## Parser interface and behavior

```python
unwrap_saved(payload: object, field: str) -> list[dict[str, Any]]
parse_owned_playlists(
    payload: object, field: str = "user_playlists"
) -> list[dict[str, Any]]
```

Both raise `LibraryError`, a `ValueError` subclass with static safe messages. The parsers require a complete object envelope, the named list field, and dict rows. `unwrap_saved` requires each row to contain a boolean `external` and an `item` dict with a nonempty string/integer ID and nonempty string source. It returns deep-copied **item metadata**, not the outer wrappers, preserving IDs in their original type, order, and duplicates; it does not normalize IDs or restrict source names beyond requiring a nonempty source string.

`parse_owned_playlists` requires a nonempty string/integer ID, nonempty title, and nonnegative integer counts when present. It preserves descriptor metadata but removes the `author` field entirely. Neither parser accepts a truthy `error`, `incomplete`, `partial`, `has_more`, `next`, cursor, or pagination marker. Empty arrays are valid when the envelope is otherwise complete. No rows are truncated or silently dropped.

The frontend hydration helper supports wrapper processing for owned playlist tracks, but the nonempty owned-playlist `tracks` row shape was not verified. Do not treat it as confirmed until a redacted contract check establishes the shape.

## Safety boundaries

- This is read-only personal-collection support. Do not add POST/PATCH/DELETE library or playlist operations in this phase.
- Preserve catalogue identity as `(source, id)` and original string IDs; do not merge sources by title or artist text.
- Do not expose credentials, author identity, preview/audio URLs, or audio data in fixtures, docs, logs, or return values added by this layer.
- No catalogue-wide traversal, additional pagination loop, or unthrottled request is justified by this contract.
