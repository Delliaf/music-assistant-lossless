# Lossless catalogue and playback-quality implementation plan

> **For Hermes:** Choose direct or delegated execution proportionate to risk; use subagent-driven-development when delegation is chosen.

**Goal:** Deliver real MA artist/album/track discovery and an honest per-provider output-quality selector, preserving exact source identities and the production HA.

**Architecture:** Keep the existing authenticated paced client, private credential files and pinned MA contract. Catalogue endpoints provide read-only metadata; audio remains HTTP. The user's correction prohibits local transcoding. Native service quality is selected on a separate provider-owned device, and `_did` binds a stream to it; see `docs/native-quality-contract.md` for verified APIs and lifecycle.

**Tech Stack:** Python 3.14, aiohttp, pinned Music Assistant server `1c8a63308dfed7f4f940fa6314bf4c2adf56b44b`, MA ffmpeg helper, pytest/ruff/mypy/codespell.

## Contract observed on the real service

- POST `/api/search` JSON `{query: string}` returns arrays `tracks`, `albums`, `artists`, `playlists`, plus `top_hit`. Tracks are not a fixed fixture: a second query returned 98 tracks, 97 albums, 4 artists and 2 playlists.
- GET `/api/track/{quoted-id}?source={source}` returns `{tracks:[...]}`.
- GET `/api/album/{quoted-id}?source={source}` returns `{album:{...},tracks:[...]}`.
- GET `/api/artist/{quoted-id}?source={source}&paged=1` returns `{artist:{...},discography:{total,groups:[{items:[...],total,...}]},tracks:[...]}`. Do not claim complete discography: pagination has not been validated; ARTIST_ALBUMS is deferred unless full paging and its cap are verified.
- Album fields: `id,title,source,artists,upc,picture,explicit,label,release` (Unix timestamp), `number_of_tracks,album_type,genre`. Artist: `id,name,picture,source`. Track adds `disc_number,track_number,explicit,genre,isrc,duration,streaming_available`.
- Every identity is a literal `(source,id)`, including leading zeroes; different sources remain separate. Verify detail identity before mapping; album tracks must belong to the requested album/source.
- GET `/api/track/{id}/quality` is informational, not reliable proof of the actual stream. Actual headers decide input transport/codec.
- The earlier `quality=LOW/HIGH/LOSSLESS` query test did not use the site's real quality mechanism. Real device preferences `stream_codec_wifi` / `stream_codec_cellular` and stream `_did` were verified with `mqa→mp3→flac→mqa`: actual FLAC/MP3/FLAC/FLAC returned without local transcoding. Global `/api/me/settings` remains untouched.

## Task 1 — catalogue implementation (coding owner)

Owned: `subscription_music_dev/` and `tests/`. Extend client bounded TTL caching for artist and album detail through the same request lock/cooldown; improve cache behavior so simultaneous identical queries do not issue duplicate requests. Extend SEARCH to TRACK/ALBUM/ARTIST respecting requested types and per-type limit; deduplicate exact identities only. Return full Artist/Album models with safe artwork where appropriate, get_artist/get_album/get_album_tracks, ARTIST_TOPTRACKS from the observed artist response. Preserve not-found/auth/temporary-error distinctions, exact-ID validation and URL/privacy invariants. Do not advertise playlists, library sync, artist discography paging or unsupported mutations.

Tests: synthetic service responses for each type, different source/leading-zero identity, search limit/type filtering/dedup, album identity/membership mismatch, safe serialization, cache coalescing, failures, cancellation and unload. Existing template tests remain enabled.

## Task 2 — native service quality (same coding owner after catalogue boundary)

Expose `get_config_entries()` using pinned `ConfigEntry`, `ConfigEntryType.STRING`, `ConfigValueOption`. Native values: `mp3`, `flac`, `mqa`, with a backwards-compatible default such as `auto`. Use a separate stable opaque device UUID for each instance. Apply and read back only its native quality settings during initialization/reconfiguration, not on stream prefetch.

All qualities retain HTTP streaming; selected native quality adds the confirmed `_did` to a fresh stream URL. Return the actual observed MIME, codec and audio parameters, not a format inferred from the preference. Never implement local transcoding, reuse a browser device, modify account-global codec preferences, cache signed URLs or write music to disk. Preserve owned device on restart; remove only on authorized provider removal, with verified cleanup semantics from the native-quality contract.

Tests: config/default/invalid values, instance separation/stability, native preference PUT/readback, `_did` propagation, no fake quality query, truthful headers for MP3/FLAC, default HTTP compatibility, error/cancellation paths, collision guard and owned cleanup. No ffmpeg conversion tests because conversion is prohibited.

## Task 3 — coordinator acceptance and deployment

1. Independently check SPEC, then QUALITY against the finished source (not a moving snapshot).
2. Upload only selected public source/test/script files and verify their hashes. Run complete pytest, ruff check/format, mypy and codespell in the existing Linux image with bounded resources; no dependency or server-pin changes.
3. Run real isolated MA fixture using private read-only auth, real artist/album search/detail and MA decoding for native MP3 and FLAC with a one-second PCM bound and seek. Verify a native quality change/reload has no stale format. Do not save audio.
4. Snapshot the lab provider source, restart ONLY `ma-lab-private`, read back HTTP 200/provider-loaded/config options; preserve rollback container and data snapshot. Recheck VPN containers unchanged.
5. Update README/LOCAL_STATUS/contract with precise supported/unsupported capabilities and native device quality semantics. Make a Delliaf-only local commit; do not publish without permission.

## Operational boundaries and rollback

Use only the separate K.PL lab. Keep private auth out of Git/logs, no home HA changes, no public MA ports, no VPN changes, no browser automation required for playback. Existing failed one-shot remains retired; recurring watchdog must stay enabled while work is unfinished and be disarmed on completion/pause. A source change can be rolled back from the lab snapshot and a restart without downgrading the MA database.
