"""Import an owner-provisioned session into Music Assistant's encrypted setup data."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError

from .credentials import parse_session_bundle
from .provider import (
    CONF_CLIENT_FILE,
    CONF_DEVICE_ID,
    CONF_SESSION_FILE,
    CONF_SESSION_JSON,
    CONF_USER_AGENT,
)

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Collect only a minimal session bundle and never render a previously saved secret."""
    errors: dict[str, str | SetupFlowError] | None = None
    values = (
        {CONF_DEVICE_ID: str(uuid4())}
        if session.context.kind == "setup"
        else dict(session.context.setup_data)
    )
    can_keep_session = bool(
        values.get(CONF_SESSION_JSON)
        or (values.get(CONF_SESSION_FILE) and values.get(CONF_CLIENT_FILE))
    )
    while True:
        submitted = await session.form(
            [
                ConfigEntry(
                    key=CONF_SESSION_JSON,
                    type=ConfigEntryType.SECURE_STRING,
                    required=not can_keep_session,
                    label="Lossless.am session JSON",
                    description=(
                        "Sign in to your own account at https://lossless.am/auth in your browser. "
                        "This is manual login, not an automatic transfer to Music Assistant. "
                        "If you export a HAR, run scripts/import_lossless_har.py locally and paste "
                        "only the minimal session JSON here, never the HAR itself. The browser console "
                        "cannot read HttpOnly cookies. Leave blank to keep an existing session."
                    ),
                ),
                ConfigEntry(
                    key=CONF_USER_AGENT,
                    type=ConfigEntryType.STRING,
                    required=False,
                    label="User-Agent override",
                    description=(
                        "Optional with a new session. Leave blank to use the User-Agent in the JSON; "
                        "a User-Agent is required in one of these two places."
                    ),
                ),
            ],
            step_id="user",
            last_step=True,
            errors=errors,
        )
        bundle = submitted.get(CONF_SESSION_JSON)
        agent = submitted.get(CONF_USER_AGENT)
        candidate = dict(values)
        if bundle is None or (isinstance(bundle, str) and not bundle.strip()):
            if not can_keep_session or (
                agent is not None and (not isinstance(agent, str) or agent.strip())
            ):
                errors = {CONF_SESSION_JSON: "lossless_session_required"}
                continue
        else:
            try:
                parse_session_bundle(bundle, agent)
            except ValueError:
                errors = {CONF_SESSION_JSON: "lossless_session_invalid"}
                continue
            assert isinstance(bundle, str)
            candidate[CONF_SESSION_JSON] = bundle
            # Explicitly replace any old override when the new bundle supplies its User-Agent.
            candidate[CONF_USER_AGENT] = agent if isinstance(agent, str) else ""
        try:
            await session.finish(candidate)
        except SetupFlowError:
            errors = {"base": "lossless_session_rejected"}
        else:
            return
