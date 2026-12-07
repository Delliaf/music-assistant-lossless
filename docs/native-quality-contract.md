# Native Lossless.am quality contract

Author: Delliaf

## Verified service behavior

Public web-client sources: `https://lossless.am/_astro/AppInner.BCFLqByS.js` and `https://lossless.am/_astro/AuthCheckbox.DXCOnY4j.js`. Their static strings were inspected without executing fetched code. The site's streaming-quality selector updates a dedicated device; the account-level `user.codec` is for downloads and must not be changed by this provider.

Observed API:

- `GET /api/devices/{device_uuid}` -> `{device: {...}}` for known devices; a fresh never-registered UUID returns HTTP 404. Treat only that exact-device 404 as no saved device; propagate auth, rate-limit and other failures. After PUT, a missing/404 verification is a failed configuration, not success.
- `PUT /api/devices/{device_uuid}` with JSON `{label, platform, stream_codec_wifi, stream_codec_cellular}` -> `{device:{...}}`.
- `GET /api/devices` -> `{devices:[...]}`, rows use **`device_id`**, not `id`.
- `DELETE /api/devices/{device_uuid}` removes that device's saved settings. After deletion the exact GET still returns a device-shaped object with null `label`, `platform`, `stream_codec_wifi`, `stream_codec_cellular`, not necessarily null or 404. Verify cleanup by both cleared exact settings and absence of `device_id` from the device list.
- Stream URL parameters remain `id,source,_token,_net=wifi` and add `_did={that_device_uuid}`. No fake `quality=...` query parameter.

Native values are `mp3`, `flac`, `mqa`. `mqa` is the site's legacy name for maximum quality; do not claim that its actual audio codec is MQA or that every recording has high resolution.

Two bounded real tests on a task-owned random UUID device verified high→low→high and then `mqa→mp3→flac→mqa`, each transition followed by exact GET readback, fresh stream token, a fresh no-cache HTTP request and only 64 response bytes in memory. Track `(main,44625560)` gave:

- `mqa`: HTTP 206, MIME `audio/mp4`, codec FLAC, 44100 Hz/16-bit/stereo, 1040 kbit/s, resource size 23598182.
- `mp3`: HTTP 206, MIME `audio/mpeg`, codec MP3, 44100 Hz/stereo, 320 kbit/s, resource size 7262040; different 64-byte prefix hash.
- `flac`: same lossless transport/metadata as maximum for this CD-resolution recording.
- Back to `mqa`: original lossless prefix and format restored.

Responses have `Cache-Control: no-store`; no audio, access tokens or signed URLs were saved. The second probe's task-owned device removal was independently read back using the correct `device_id` field. Existing device preferences and global account settings were never changed.

The earlier identical outputs for `quality=LOW/HIGH/LOSSLESS` did not test the actual native quality mechanism. The supported native quality path is now demonstrated; do not retain the earlier conclusion that lower qualities are unavailable.

## Implementation boundary for the coding owner

Local transcoding is explicitly prohibited by the user's latest correction. Preserve MA `StreamType.HTTP`; no custom ffmpeg/get_audio_stream implementation, MP3-128 conversion, fake source quality or account-global preference updates.

1. Add provider `get_config_entries()` using pinned ConfigEntry/ConfigValueOption; explicit quality values `mp3`, `flac`, `mqa`, with **`mqa` / maximum available as the default per the latest user request**. Labels: MP3, lossless/CD, maximum available. Never guarantee a sample rate/bitrate solely from the selection.
2. Each configured MA provider instance uses its own stable opaque UUID. Prefer a persisted setup-only UUID generated once; for older configurations derive a stable UUID from MA server/instance identity without hostname, username, tokens or paths. It must not reuse a browser/device ID. Distinct MA instances must not overwrite one another.
3. Validate login, then create/update ONLY this task-owned device in handle_async_init/config-reload, not while get_stream_details prefetches. Use existing async throttling and request error handling. First read existing exact device; never overwrite a non-owned labelled record on an unexpected collision. PUT only when the chosen fields actually differ, then GET and verify them before claiming configuration applied.
4. get_stream_details adds the confirmed `_did` only when explicit native quality is configured, and resolves a fresh token/observed headers. Do not cache signed URLs or reuse stale details across a quality reconfiguration. Preserve exact catalogue identity and report the actual returned transport and codec.
5. Normal unload/restart preserves the owned device. Removal may delete only the instance-owned device; cleanup failures must be sanitized and must not mask cancellation. Do not delete other account devices or change global codec/download preferences.
6. Add offline tests for config/default/invalid values, instance separation/stability, native PUT/readback, cookie/header isolation, `_did` propagation, no `quality` parameter, all three choices, truthful format metadata, default backwards compatibility, HTTP error/429/cancellation, wrong readback/ownership and owned removal semantics. Keep existing catalogue tests.

Coordinator acceptance requires the full Linux checks, actual source loading and MA decoding for native MP3 and FLAC, a quality change/reload with no stale queued StreamDetails, and unchanged home HA/VPN services. The pinned core reuses unexpired queue-item details or a valid buffer; a preference change with the same `_did` must not make an old cached codec contradict a newly-opened stream. This boundary is explicitly in the live test, not covered by direct get_stream_details calls alone. Published images/dependency pins remain unchanged.
