# Lossless.am Discovery Collections Implementation Plan

> **For Hermes:** Execute this bounded feature directly, using independent read-only API research. Review specification before quality; do not expand into a server redesign.

**Goal:** Expose the service's real new/popular and other supported discovery sections in Music Assistant, including future sections when the same supported response format makes them discoverable.

**Architecture:** Keep discovery separate from the user's saved library. Reuse the authenticated, paced, coalescing client and exact source-qualified catalog adapters. Implement MA's native recommendation descriptors/items interface and keep the standard library Browse paths. The pinned MA contract requires descriptors to be static/cached and free of awaited live backend calls; fetch contents separately and refresh known section descriptors without a catalog scan.

**Tech Stack:** Python 3.14, aiohttp, pinned Music Assistant server/models, pytest, deterministic embedded HA add-on archive.

---

### 1. Confirm the bounded service contract
- Inspect the actual public Lossless.am frontend request and section rendering code. Record exact route, response envelopes, names, source semantics and whether the section registry is dynamic or frontend-defined. Do not invent routes or claim arbitrary future API compatibility.
- Read pinned `MusicProvider.get_recommendations`, `get_recommendation_items`, native Browse behavior and `RecommendationFolder` model.
- Acceptance: an implementable source-backed request/response contract and no credential or account preference mutation.

### 2. Implement and test discovery
- Modify `subscription_music_dev/client.py`, `subscription_music_dev/provider.py`, `subscription_music_dev/__init__.py`; create a small `subscription_music_dev/discovery.py` adapter only if the confirmed response needs it.
- Add `tests/test_discovery.py` and focused integration regressions. Confirm RED before the implementation, then GREEN in the real Linux runtime.
- Contract: preserve backend ordering and `(source, id)` identity, use existing metadata parsers, never turn discovery into saved library entries, never resolve every item on list display, and never leak service audio addresses.
- Future sections: derive IDs/descriptors only from a supported metadata envelope actually returned by the service; tolerate unrelated fields without treating malformed advertised content as successful empty data. Unknown future media/API protocols remain unsupported, not fabricated.
- Errors and lifecycle: honor service cooldown/cache, avoid duplicate concurrent fetches, do not disable working search/library solely for an optional discovery outage, and stop any owned refresh task before closing HTTP.

### 3. Verify and publish
- Update `scripts/package_addon.py` allowlist if adding a runtime module; rebuild/check `music_assistant_lossless/provider-source.tar.gz`.
- Bump provider/package/add-on versions consistently and describe the actual behavior/limits in `README.md`.
- Use existing K.PL Linux lab and constrained throwaway QA containers. Run compilation, focused tests, full pytest, Ruff check/format, mypy, codespell and package checks. No home or VPN changes during development.
- Commit as Delliaf, push a topic branch, open a focused PR and verify remote head and actual CI. Do not claim fixture data as live service acceptance.

### 4. Owner home rollout and acceptance
- Before changing the current working Lossless.am DEV add-on, re-check scoped target, space, backup and player-idle state. Preserve the stopped original MA and both add-ons' startup policies.
- Use a new verified target-only backup and update/restart only the Lossless.am DEV add-on. Do not delete backups or alter other provider configuration.
- Read back exact version/state/provider capability; verify real native recommendation descriptors, nonempty new/popular contents and other actual sections, source identities and library regression counts through the owner's existing authorized API.
- No audible playback. Rollback uses the target-only backup if necessary; backup existence is not a tested restore.
