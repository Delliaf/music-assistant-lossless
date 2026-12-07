"""Synthetic tests for the local Lossless.am HAR importer. Author: Delliaf."""
# ruff: noqa: D101, D102, D103, PT009, PT027, PLC0415, SLF001

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

from scripts import import_lossless_har as importer

ACCESS_OLD = "aaa.bbb.ccc"
REFRESH_OLD = "ddd.eee.fff"
ACCESS_NEW = "ggg.hhh.iii"
REFRESH_NEW = "jjj.kkk.lll"
UA = "SyntheticTest/1.0"


def cookies(access: str = ACCESS_OLD, refresh: str = REFRESH_OLD) -> list[dict[str, str]]:
    return [
        {"name": "jwt_access", "value": access},
        {"name": "jwt_refresh", "value": refresh},
        {"name": "has_session", "value": "true"},
    ]


def entry(
    url: str = "https://lossless.am/api/me",
    request_cookies: list[dict[str, str]] | None = None,
    response_cookies: list[dict[str, str]] | None = None,
    request_headers: list[dict[str, str]] | None = None,
    response_headers: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "request": {
            "url": url,
            "cookies": request_cookies or [],
            "headers": [{"name": "User-Agent", "value": UA}, *(request_headers or [])],
        },
        "response": {"cookies": response_cookies or [], "headers": response_headers or []},
    }


def har(*entries: dict[str, object]) -> dict[str, object]:
    return {"log": {"entries": list(entries)}}


class HarImportTests(unittest.TestCase):
    def test_extract_response_cookies_and_ignore_untrusted_origins(self) -> None:
        foreign = entry(
            "https://evil.example/", response_cookies=cookies("bad.bad.bad", "bad.bad.bad")
        )
        good = entry(response_cookies=cookies())
        bundle = importer.extract_bundle(har(foreign, good))
        self.assertEqual(
            bundle,
            {
                "jwt_access": ACCESS_OLD,
                "jwt_refresh": REFRESH_OLD,
                "has_session": "true",
                "user_agent": UA,
            },
        )
        for url in (
            "http://lossless.am/",
            "https://lossless.am.evil/",
            "https://evil@lossless.am/",
        ):
            with self.subTest(url=url), self.assertRaises(importer.ImportErrorSafe):
                importer.extract_bundle(har(entry(url, response_cookies=cookies())))

    def test_extract_request_cookie_and_response_set_cookie_headers(self) -> None:
        req = entry(
            request_headers=[
                {
                    "name": "Cookie",
                    "value": f"jwt_access={ACCESS_OLD}; jwt_refresh={REFRESH_OLD}; has_session=true",
                }
            ]
        )
        self.assertEqual(importer.extract_bundle(har(req))["jwt_refresh"], REFRESH_OLD)
        response = entry(
            response_headers=[
                {"name": "Set-Cookie", "value": f"jwt_access={ACCESS_NEW}; Path=/; HttpOnly"},
                {"name": "Set-Cookie", "value": f"jwt_refresh={REFRESH_NEW}; Path=/; HttpOnly"},
                {"name": "Set-Cookie", "value": "has_session=true; Path=/"},
            ]
        )
        result = importer.extract_bundle(har(response))
        self.assertEqual((result["jwt_access"], result["jwt_refresh"]), (ACCESS_NEW, REFRESH_NEW))

    def test_response_rotation_is_coherent_and_beats_inflight_request(self) -> None:
        old_request = entry(request_cookies=cookies())
        rotated = entry(
            request_cookies=cookies(),
            response_cookies=cookies(ACCESS_NEW, REFRESH_NEW),
        )
        result = importer.extract_bundle(har(old_request, rotated))
        self.assertEqual((result["jwt_access"], result["jwt_refresh"]), (ACCESS_NEW, REFRESH_NEW))
        mixed = entry(
            response_cookies=[
                {"name": "jwt_access", "value": ACCESS_NEW},
                {"name": "jwt_refresh", "value": REFRESH_OLD},
                {"name": "has_session", "value": "true"},
            ]
        )
        self.assertEqual(importer.extract_bundle(har(mixed))["jwt_access"], ACCESS_NEW)

    def test_latest_explicit_clear_rejects_without_resurrecting_old_request(self) -> None:
        logged_out = entry(
            response_headers=[
                {"name": "Set-Cookie", "value": "jwt_refresh=; Max-Age=0; Path=/"},
            ]
        )
        with self.assertRaisesRegex(importer.ImportErrorSafe, "cleared"):
            importer.extract_bundle(har(entry(request_cookies=cookies()), logged_out))

    def test_redacted_malformed_and_non_cookie_values_are_rejected_safely(self) -> None:
        bad = entry(response_cookies=cookies("[redacted]", REFRESH_OLD))
        with self.assertRaises(importer.ImportErrorSafe) as caught:
            importer.extract_bundle(har(bad))
        self.assertNotIn("[redacted]", str(caught.exception))
        self.assertNotIn(ACCESS_OLD, str(caught.exception))
        with self.assertRaises(importer.ImportErrorSafe):
            importer.extract_bundle(
                har(entry(response_cookies=[*cookies(), {"name": "has_session", "value": "false"}]))
            )
        with self.assertRaises(importer.ImportErrorSafe):
            importer.extract_bundle({"not_log": {}})
        with self.assertRaises(importer.ImportErrorSafe):
            importer.extract_bundle(
                har(
                    entry(
                        request_cookies=[
                            {"name": "jwt_access", "value": ACCESS_OLD},
                        ]
                    )
                )
            )

    def test_output_must_be_new_and_outside_checkout(self) -> None:
        bundle = {
            "jwt_access": ACCESS_OLD,
            "jwt_refresh": REFRESH_OLD,
            "has_session": "true",
            "user_agent": UA,
        }
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            checkout = base / "project"
            checkout.mkdir()
            with self.assertRaisesRegex(importer.ImportErrorSafe, "outside"):
                importer.write_private_bundle(checkout / "credentials.json", bundle, checkout)
            output = base / "bundle.json"
            importer.write_private_bundle(output, bundle, checkout)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), bundle)
            with self.assertRaisesRegex(importer.ImportErrorSafe, "already exists"):
                importer.write_private_bundle(output, bundle, checkout)
            self.assertEqual(list(base.glob(".lossless-import-*")), [])

    def test_cli_summary_does_not_disclose_bundle_values(self) -> None:
        from scripts.import_lossless_har import main

        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            source = base / "input.har"
            output = base / "bundle.json"
            source.write_text(json.dumps(har(entry(response_cookies=cookies()))), encoding="utf-8")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = main([str(source), "--output", str(output)])
            self.assertEqual(status, 0)
            self.assertNotIn(ACCESS_OLD, stdout.getvalue() + stderr.getvalue())
            self.assertNotIn(REFRESH_OLD, stdout.getvalue() + stderr.getvalue())
            self.assertTrue(output.exists())

    @unittest.skipUnless(os.name == "nt", "Windows ACL branch only")
    def test_windows_acl_uses_current_sid_and_disables_inheritance(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "private.tmp"
            target.touch()
            with (
                mock.patch.object(importer, "_current_sid", return_value="S-1-5-21-123"),
                mock.patch("scripts.import_lossless_har.os.name", "nt"),
                mock.patch("scripts.import_lossless_har.subprocess.run") as run,
            ):
                importer._make_private(target)
            args = run.call_args.args[0]
            self.assertTrue(args[0].lower().endswith("\\icacls.exe"))
            self.assertIn("/inheritance:r", args)
            self.assertIn("*S-1-5-21-123:F", args)
            self.assertIn("/reset", run.call_args_list[0].args[0])
            self.assertEqual(run.call_count, 2)

    def test_refresh_response_without_reissued_marker_beats_stale_request(self) -> None:
        rotated = entry(response_cookies=cookies(ACCESS_NEW, REFRESH_NEW)[:2])
        stale = entry(request_cookies=cookies())
        result = importer.extract_bundle(har(rotated, stale))
        self.assertEqual(result["jwt_access"], ACCESS_NEW)
        self.assertEqual(result["jwt_refresh"], REFRESH_NEW)
        self.assertEqual(result["has_session"], "1")

    def test_expired_cookie_with_nonempty_value_is_not_resurrected(self) -> None:
        cleared = entry(
            response_headers=[
                {
                    "name": "Set-Cookie",
                    "value": "jwt_refresh=deleted; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/",
                }
            ]
        )
        with self.assertRaisesRegex(importer.ImportErrorSafe, "cleared"):
            importer.extract_bundle(har(entry(request_cookies=cookies()), cleared))

    def test_bundle_matches_provider_header_limits(self) -> None:
        invalid = entry(
            response_cookies=[*cookies(), {"name": "has_session", "value": "x; injected=1"}]
        )
        with self.assertRaises(importer.ImportErrorSafe):
            importer.extract_bundle(har(invalid))
        ua = entry(response_cookies=cookies())
        cast("dict[str, object]", ua["request"])["headers"] = [
            {"name": "User-Agent", "value": "NonASCII/é"}
        ]
        with self.assertRaises(importer.ImportErrorSafe):
            importer.extract_bundle(har(ua))
        cast("dict[str, object]", ua["request"])["headers"] = [
            {"name": "User-Agent", "value": "   "}
        ]
        with self.assertRaises(importer.ImportErrorSafe):
            importer.extract_bundle(har(ua))

    def test_failed_output_readback_removes_only_the_new_bundle(self) -> None:
        bundle = importer.extract_bundle(har(entry(response_cookies=cookies())))
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "new.json"
            with (
                mock.patch.object(
                    Path, "read_bytes", side_effect=OSError("synthetic readback failure")
                ),
                self.assertRaises(importer.ImportErrorSafe),
            ):
                importer.write_private_bundle(output, bundle, Path(root) / "checkout")
            self.assertFalse(output.exists())
            self.assertFalse(list(Path(root).glob(".lossless-import-*")))

    def test_expiry_is_evaluated_at_capture_and_not_import_time(self) -> None:
        recorded = entry(
            response_cookies=cookies(),
            response_headers=[
                {
                    "name": "Set-Cookie",
                    "value": f"jwt_access={ACCESS_OLD}; Expires=Sun, 02 Feb 2020 00:00:00 GMT; Path=/",
                }
            ],
        )
        recorded["startedDateTime"] = "2020-01-01T00:00:00+00:00"
        self.assertEqual(importer.extract_bundle(har(recorded))["jwt_access"], ACCESS_OLD)

    def test_duplicate_nonfinite_and_oversized_har_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "fixture.har"
            source.write_text('{"log":{},"log":{}}', encoding="utf-8")
            with self.assertRaisesRegex(importer.ImportErrorSafe, "duplicate"):
                importer._load_har(source)
            source.write_text('{"value":NaN}', encoding="utf-8")
            with self.assertRaisesRegex(importer.ImportErrorSafe, "non-finite"):
                importer._load_har(source)
            with (
                mock.patch.object(importer, "MAX_HAR_BYTES", 3),
                self.assertRaisesRegex(importer.ImportErrorSafe, "limit"),
            ):
                importer._load_har(source)


if __name__ == "__main__":
    unittest.main()
