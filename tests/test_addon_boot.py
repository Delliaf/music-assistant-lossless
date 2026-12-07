"""Exercise ownership and cleanup of the CI-only boot harness. Author: Delliaf."""

# ruff: noqa: PT009, PT027 - intentionally stdlib unittest, runnable without MA/pytest

import contextlib
import io
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts import check_addon_boot as boot

_ID = "a" * 64


def _docker_path(_name: str) -> str:
    return "docker"


@patch("scripts.check_addon_boot.which", new=_docker_path)
class BootHarnessTests(unittest.TestCase):
    """Use a fake Docker transport, never an actual container or music account."""

    def test_success_cleans_exact_registered_container(self) -> None:
        """Keep the image's default command and remove exactly the new container."""
        with (
            patch(
                "scripts.check_addon_boot.subprocess.run", return_value=SimpleNamespace(stdout=_ID)
            ) as run,
            patch.object(boot, "_version", return_value="2.11.0.fixture"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            boot.main()
        created, started, removed = run.call_args_list
        self.assertEqual(created.args[0][:2], ["docker", "create"])
        self.assertEqual(created.args[0][-1], "lossless-ma-ci:verify")
        self.assertEqual(started.args[0], ["docker", "start", _ID])
        self.assertEqual(removed.args[0], ["docker", "rm", "--force", _ID])

    def test_start_failure_still_cleans_registered_container(self) -> None:
        """A failed start cannot leave a created container orphaned."""
        with patch("scripts.check_addon_boot.subprocess.run") as run:
            run.side_effect = [
                SimpleNamespace(stdout=_ID),
                subprocess.CalledProcessError(1, "docker"),
                None,
            ]
            with self.assertRaises(subprocess.CalledProcessError):
                boot.main()
        self.assertEqual(run.call_args.args[0], ["docker", "rm", "--force", _ID])

    def test_deadline_failure_cleans_registered_container(self) -> None:
        """Readiness has a finite deadline independent of server behavior."""
        with (
            patch(
                "scripts.check_addon_boot.subprocess.run", return_value=SimpleNamespace(stdout=_ID)
            ) as run,
            patch("scripts.check_addon_boot.time.monotonic", side_effect=[0, 81]),
            self.assertRaises(TimeoutError),
        ):
            boot.main()
        self.assertEqual(run.call_args.args[0], ["docker", "rm", "--force", _ID])

    def test_create_failure_never_removes_an_unknown_container(self) -> None:
        """Do not issue cleanup by a reusable name when no container was created."""
        with (
            patch(
                "scripts.check_addon_boot.subprocess.run",
                side_effect=subprocess.CalledProcessError(1, "docker"),
            ) as run,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            boot.main()
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
