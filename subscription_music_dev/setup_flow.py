"""Configure paths to owner-provisioned private credentials, not browser secrets."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError

from .provider import CONF_CLIENT_FILE, CONF_DEVICE_ID, CONF_SESSION_FILE

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Collect file paths; provider initialization verifies permissions and account access."""
    errors: dict[str, str | SetupFlowError] | None = None
    values = dict(session.context.setup_data)
    if session.context.kind == "setup" and CONF_DEVICE_ID not in values:
        values[CONF_DEVICE_ID] = str(uuid4())
    while True:
        submitted = await session.form(
            [
                ConfigEntry(
                    key=CONF_SESSION_FILE,
                    type=ConfigEntryType.STRING,
                    required=True,
                    label="Private session JSON file",
                    description="Absolute server path to an owner-only session file; never paste tokens here.",
                    value=values.get(CONF_SESSION_FILE),
                ),
                ConfigEntry(
                    key=CONF_CLIENT_FILE,
                    type=ConfigEntryType.STRING,
                    required=True,
                    label="Private HTTP client configuration JSON file",
                    description="Absolute server path to a private JSON file containing user_agent.",
                    value=values.get(CONF_CLIENT_FILE),
                ),
            ],
            step_id="user",
            last_step=True,
            errors=errors,
        )
        values.update(
            {
                key: submitted[key]
                for key in (CONF_SESSION_FILE, CONF_CLIENT_FILE)
                if key in submitted
            }
        )
        try:
            await session.finish(values)
        except SetupFlowError as error:
            errors = {"base": error}
        else:
            return
