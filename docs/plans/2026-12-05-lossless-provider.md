# Lossless.am provider Implementation Plan

> **For Hermes:** Direct bounded execution; preserve stable Home Assistant and the pinned development server unless an actual compatibility issue requires an update.

**Goal:** Replace generated test tones with authenticated Lossless.am track search, exact-copy metadata and real streaming on the isolated K.PL lab.

**Architecture:** Keep `subscription_music_dev` identity to preserve the external loader. Use one asynchronous client with explicit per-request credentials, User-Agent, pacing, bounded metadata cache and fail-closed error handling. Store session and client configuration outside the repository in a read-only private mount. Encode item identity from exact `(source,id)` pairs; do not merge remasters or guess unknown quality. Return server-side stream details with the observed MP4 transport, never audio URLs in catalogue items.

**Tech Stack:** Python 3.14, pinned Music Assistant server/models, aiohttp, pytest, Ruff.

## Tasks and acceptance

1. Inspect runtime and measured API contract. Keep server commit `1c8a63308dfed7f4f940fa6314bf4c2adf56b44b` if it supports required provider/setup/stream APIs; latest stable lacks the same external loader and is not an automatic upgrade target. Capture a tiny Range response and sanitized metadata only.
2. Add async `client.py`, `credentials.py` and focused tests: auth rejection, 451, 429/Retry-After cooldown, no implicit redirects/secret logging, identity validation and session-file reload. Add secure setup flow and real provider implementation. Keep library mutations, account settings and speculative native sources out of scope.
3. Run offline tests and static checks in the resource-limited Linux lab. Diagnose the existing full-server fixture hang separately; do not misreport parsing/unit checks as server playback.
4. Snapshot lab code/config before changing it, mount credentials read-only, set `PYTHONDEVMODE=1`, restart only the task-owned lab container and read back HTTP readiness and provider manifest. Run a direct provider live integration harness (search -> exact track -> stream details -> bounded real decoding) with a fresh isolated MA data directory and no home-speaker commands. Verify unload/reload and seek when supported.
5. Update README/current status and preserve a Delliaf-only local commit. Do not publish, modify Home Assistant, update unrelated packages, expose public ports or expand disk usage substantially. Report verified live milestones separately from pending UI/onboarding and full playback-device tests.

## Rollback

Restore the lab's prior provider source and original container configuration from the task-owned snapshot; do not migrate or replace production data. Preserve private credentials and all VPN containers. Check free disk and the existing VPN baseline after deployment.
