# Two-source search contract

Author: Delliaf

## Authorization and verified API

The owner explicitly approved temporary account-level source switching WITH restoration after being told it can briefly affect the website's search. This permits changing only `alternative_search` during source-specific searches. It does not permit changing download codec, subscription, library, credentials or other account settings.

The site advertises `GET /api/sources` with `hydratable: ["yandex","zvuk"]`; `known` also lists Qobuz/Tidal/Deezer/SoundCloud, but their listing is not proof of available subscription access. This feature implements only the two confirmed catalogues:

- Яндекс: wire identity source **`main`**, `alternative_search=false`.
- Звук: wire identity source **`alt2`**, `alternative_search=true`.

Verified native search selection: GET `/api/me` → read boolean `user.alternative_search`; PATCH `/api/me/settings` JSON with ONLY `{alternative_search: boolean}`; GET `/api/me` verifies it; POST `/api/search` JSON `{query:string}` searches the selected catalogue. Restore the exact original boolean in finally and read it back before claiming success.

A bounded live test used query `Queen Bohemian Rhapsody` and obtained:

- false/main: 60 tracks, 11 albums, 3 artists, every track source main.
- true/alt2: 99 tracks, 99 albums, 4 artists, every track source alt2.
- Original true was independently restored/read back. No unrelated settings changed.

No per-request override was established: `/api/search/{yandex,zvuk,main,alt2}` returned 404; `source` in body/query and `alternative_search` in body/query were ignored on fresh searches. Do not invent such routes or claim that a preference field in a search body selects a source.

## Required product defaults

`source_mode`: both (default), main, alt2. User-facing labels: Оба источника, Яндекс, Звук. `native_quality`: mqa/default maximum available; mp3/flac remain optional service-native choices. No local transcoding. Maximum is requested in each selected source; it does not imply every recording is lossless or has the same master.

Preserve exact `(source,id)` identities across search, lookup and playback. Do not replace an explicitly selected recording with a title match or discard a lower-quality-only recording. Deduplicate only identical source+ID. In both mode request each catalogue once, then interleave ranked per-source results before applying the MA per-type limit so a full first catalogue cannot hide the second. A limit is a result bound, not a licence to walk the entire catalogue; the backend currently caps each response. Keep each source's relevance order.

## Transaction and cache boundary

- Serialize the entire read-original → switch/readback → search → restore/readback sequence under a lock shared by every instance using the same account in one MA process. Identity should come from the validated account ID in memory, not tokens, username or hostname; token refresh must not create an independent lock. Do not print that identity.
- Cache/coalesce using source mode AND query, not query alone. Cache hits must not switch account preferences; both-mode aggregation and single-source lookup must never leak the other source's cached result. Expiring or rejected requests must not be cached as a successful empty catalogue.
- On cancellation or exception, restore in finally, shield the bounded restoration from caller cancellation and let cancellation propagate after cleanup. Respect service Retry-After/cooldown; never run a retry storm to restore. If restoration cannot be confirmed, fail visibly/safely, retain an ownership-scoped recovery marker and do not silently return successful results.
- Persist minimal recovery intent before a global write in MA's private writable storage, outside source folders and the read-only auth directory. Record only the original/last-attempted boolean and an opaque account/instance binding; no auth token. Use private permissions, atomic replacement and off-loop fsync. Verify exact restoration before clearing it; check/reconcile an existing owned marker on startup rather than silently beginning a new transaction.
- An async in-process lock cannot isolate another MA server or the website. Do not advertise cross-host transaction isolation. Config text should disclose that source selection temporarily uses a shared account preference. User has accepted the brief website effect; unrelated account settings must never be serialized back as a whole object.
- A failure from one source is not proof of an empty catalogue. Preserve structured auth, 429 and temporary error handling and source-restore failure. Prefer clear failure over misleading completeness. Do not change streaming source identity when search mode changes later.

## Acceptance

Offline tests: default both/max; main-only and alt2-only; shared-account concurrent instances; token refresh reuses account lock; source-scoped cache and coalescing; fair per-type merging/dedup and limits; source readback/identity mismatch; cancellation while a request is in flight; exception/429/restoration failure and recovery marker; restoration uses ONLY the exact boolean; stable stream source after mode change. Preserve the existing 75-test baseline and native quality regressions. Independent full Linux pytest/ruff/mypy/codespell plus real two-source search/restoration and MA decoding remain mandatory before readiness.
