"""Exercise native refresh and cold token reload without printing credentials. Author: Delliaf."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import aiohttp

from subscription_music_dev.auth_session import AuthSession
from subscription_music_dev.client import LosslessClient
from subscription_music_dev.credentials import load_credentials


async def run(storage: Path, *, verify_only: bool) -> None:
    """Use the production-owned store only while the lab process is stopped."""
    credentials = await asyncio.to_thread(
        load_credentials, "/auth/lossless-session.json", "/auth/client.json"
    )
    auth = await AuthSession.open(storage, "/auth/lossless-session.json", credentials)
    if verify_only:
        assert auth.access_token != credentials.access_token
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        client = LosslessClient(
            session,
            access_token=credentials.access_token,
            user_agent=credentials.user_agent,
            has_session=credentials.has_session,
            auth_session=auth,
        )
        try:
            account = await client.validate()
            if not verify_only:
                before = auth.access_token
                remaining = await auth.refresh_after(
                    before,
                    client._exchange_refresh,  # noqa: SLF001 - exercise the actual bounded exchange
                )
                assert remaining == 0
                assert auth.access_token != before
                assert await client.validate() == account
            print(
                json.dumps(
                    {
                        "native_refresh": not verify_only,
                        "cold_saved_pair_loaded": verify_only,
                        "authenticated_readback": True,
                        "secrets_printed": False,
                    }
                ),
                flush=True,
            )
        finally:
            await client.drain()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-path", type=Path, default=Path("/lab/data"))
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(asyncio.wait_for(run(args.storage_path, verify_only=args.verify_only), 60))
    except Exception as error:  # noqa: BLE001 - prevent private response addresses in diagnostics
        print("AUTH_LIVE_CHECK_FAILED", type(error).__name__, flush=True)
        raise SystemExit(1) from None
