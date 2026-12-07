"""Boundedly smoke-test the built add-on entrypoint without credentials. Author: Delliaf."""

from __future__ import annotations

import json
import subprocess
import time
from shutil import which
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from uuid import uuid4

_IMAGE = "lossless-ma-ci:verify"
_INFO = "http://127.0.0.1:18095/info"


def _version() -> str | None:
    try:
        with urlopen(_INFO, timeout=2) as response:
            value: object = json.loads(response.read(65536))
    except HTTPError as error:
        error.close()
        return None
    except URLError, OSError, ValueError:
        return None
    if isinstance(value, dict):
        version = value.get("server_version")
        if isinstance(version, str) and version.startswith("2.11."):
            return version
    return None


def main() -> None:
    """Boot and clean up exactly one owned container; never contact the music service."""
    docker = which("docker")
    if docker is None:
        raise RuntimeError("Docker CLI is required")
    container: str | None = None
    try:
        result = subprocess.run(  # noqa: S603 - fixed Docker command; no shell or secrets
            [
                docker,
                "create",
                "--name",
                f"lossless-boot-{uuid4().hex}",
                "--memory",
                "2g",
                "--cpus",
                "2",
                "--pids-limit",
                "256",
                "--publish",
                "127.0.0.1:18095:8095",
                "--tmpfs",
                "/data:rw,mode=700,size=512m",
                "--env",
                "MASS_SAFE_MODE=1",
                _IMAGE,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        container = result.stdout.strip()
        if len(container) != 64 or any(char not in "0123456789abcdef" for char in container):
            raise RuntimeError("Docker returned an invalid container identity")
        subprocess.run(  # noqa: S603 - start only the newly registered container
            [docker, "start", container],
            capture_output=True,
            check=True,
            timeout=30,
        )
        deadline = time.monotonic() + 80
        while time.monotonic() < deadline:
            if version := _version():
                print(
                    json.dumps(
                        {
                            "http_info": 200,
                            "server_version": version,
                            "mode": "safe-mode entrypoint smoke only",
                        }
                    )
                )
                return
            state = subprocess.run(  # noqa: S603 - validated exact owned container ID
                [docker, "inspect", "--format", "{{json .State.Running}}", container],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            if state.stdout.strip() != "true":
                raise RuntimeError("Add-on process exited before becoming ready")
            time.sleep(2)
        raise TimeoutError("Add-on HTTP readiness deadline exceeded")
    finally:
        if (
            container is not None
            and len(container) == 64
            and all(char in "0123456789abcdef" for char in container)
        ):
            subprocess.run(  # noqa: S603 - remove only the container created above
                [docker, "rm", "--force", container],
                capture_output=True,
                check=True,
                timeout=30,
            )


if __name__ == "__main__":
    main()
