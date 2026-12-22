"""Provisioning as an interactive setup flow, instead of buttons on a form.

The options page (``get_config_entries`` + ``handle_config_action``) is
request/response: a button runs, the whole form is rebuilt, and the only way to
report what happened is a synthesized label read on the next render. That is why
the long operations here -- a library upload that is minutes of work, an Amazon
consent round trip, a skill creation that validates asynchronously -- have never
had anywhere to show progress. They were handed to Music Assistant's task list
and reported nothing back, or returned a URL as plain text for the operator to
copy.

Music Assistant 2.10 has a second surface built for exactly this. A setup flow
is one coroutine that drives the user through steps over a websocket: a form
that re-prompts a single bad field, an external step that opens a URL and
resumes when it is answered, a progress step that streams a live fraction. This
module is that coroutine. It does not reimplement any of the operations; every
step is one call into ``setup_ops``, the same functions the options page runs,
wrapped so the blocking work stays off the event loop and its progress reaches
the client as it happens.

Two surfaces, deliberately: the everyday settings (the invocation name, the
music server, which providers to catalog) and the granular re-run/recovery
buttons stay on the options page, where they can be reached at any time without
walking a linear flow. This flow owns first-run provisioning and, more
importantly, the reconfigure path -- the live "set it up / fix it" wizard that a
decayed skill or a fresh install needs.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import (
    AbortFlow,
    SetupFlowError,
    StepExpiredError,
)

from . import alexapy_compat
from . import push_auth
from . import push_signin
from . import setup_ops
from . import setup_state as store
from . import setup_steps
from . import smapi_rest
from . import subsonic
from .settings import (
    CONF_AMAZON_URL,
    CONF_OTP_SECRET,
    CONF_PASSWORD,
    CONF_USERNAME,
)
from .wizard import CONF_LWA_CLIENT_ID, CONF_LWA_CLIENT_SECRET, CONF_VENDOR_ID

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

# How often the Amazon consent step re-checks whether the redirect has landed.
# The redirect is handled by this provider's own /setup/oauth/callback route,
# which writes the refresh token; the flow only watches for connected() to flip.
_CONNECT_POLL_SECONDS = 2.0


async def run_setup(session: SetupSession) -> None:
    """
    Drive provisioning as an interactive flow.

    A brand-new instance (``kind == "setup"``) has no configuration yet -- there
    is nothing to provision until the operator has filled in the music server,
    the public endpoint and the Amazon credentials on the options page -- so it
    is created immediately and the provisioning wizard is left for the
    reconfigure path. A reconfigure runs against a loaded, configured instance,
    which is what lets every step below read live state and act on it.

    :param session: The setup session driving the flow.
    """
    if session.context.kind != "reconfigure":
        # First-run stays zero-input, matching the behaviour before this flow
        # existed: create the bare instance so the operator can configure it,
        # then run this same wizard from the instance's Reconfigure action.
        await session.finish({})
        return

    # Reconfigure now serves two distinct jobs -- provisioning the skill, and
    # reconnecting live updates -- so it opens by asking which. Reconnecting is
    # its own path precisely so it does not drag a library re-upload behind it.
    task = await _choose_task(session)
    if task == "push":
        await _connect_push(session)
        await _apply(session, note=(
            "Live updates are connected. Applying will reload the Alexa "
            "provider so they take effect."))
        return

    values = session.context.values
    public_base = str(values.get("public_base") or "")
    alias = str(values.get("alias") or "")
    vendor = str(values.get(CONF_VENDOR_ID) or "")

    await _check_server(session)
    await _check_endpoint(session, public_base)
    await _connect_amazon(session)
    await _provision(session, alias=alias, public_base=public_base, vendor=vendor)
    await _upload(session)
    await _apply(session)


async def _choose_task(session: SetupSession) -> str:
    """Ask whether this reconfigure sets up the skill or reconnects live updates.

    :param session: The setup session driving the flow.
    :return: ``"full"`` for provisioning, ``"push"`` for the live-updates sign-in.
    """
    submitted = await session.form(
        [ConfigEntry(
            key="task",
            type=ConfigEntryType.STRING,
            label="What do you want to do?",
            default_value="full",
            required=True,
            options=[
                ConfigValueOption(
                    title="Set up or repair the skill", value="full"),
                ConfigValueOption(
                    title="Reconnect live updates (Amazon sign-in)",
                    value="push"),
            ],
        )],
        step_id="task",
        last_step=False,
    )
    return str(submitted.get("task") or "full")


async def _connect_push(session: SetupSession) -> None:
    """Sign in to the Amazon account so live updates can reconnect.

    The account credentials already live in the provider's config (the REST side
    runs on them), so they are read from there rather than retyped; the operator
    only completes Amazon's own login page, which the sign-in opens as an
    external step. A failure re-offers the step with the reason rather than
    aborting, because a mistyped code or a closed window is a retry, not a dead
    end.

    :param session: The setup session driving the flow.
    """
    mass = session.mass
    instance_id = session.context.instance_id
    logger = logging.getLogger(__name__)

    stored = await mass.config.get_provider_config(instance_id)
    email = str(stored.get_value(CONF_USERNAME) or "")
    password = str(stored.get_value(CONF_PASSWORD) or "")
    otp_secret = str(stored.get_value(CONF_OTP_SECRET) or "")
    amazon_url = str(stored.get_value(CONF_AMAZON_URL) or "amazon.com")
    if not (email and password):
        await _halt(
            session,
            "push",
            "Set the Amazon account email and password on the options page "
            "first, then run this again.",
            "push_credentials_missing",
        )

    storage = pathlib.Path(mass.storage_path)
    auth = push_auth.PushAuth(
        store_path=str(storage / "ma_alexa" / "push-auth.json"),
        url=amazon_url,
        email=email,
        logger=logger,
    )
    cookie_path = alexapy_compat.cookie_path(str(storage), email)

    errors: dict[str, str] | None = None
    while True:
        # A form gates the external step: it lets the operator read what is
        # about to happen and, on a retry, why the last attempt failed.
        await session.form(
            [_note(
                "A sign-in window will open on Amazon. Complete it there -- "
                "including any code or captcha -- then come back.",
                "push_intro")],
            step_id="push",
            errors=errors,
            last_step=False,
        )
        state = await push_signin.sign_in(
            session, mass, auth,
            url=amazon_url,
            email=email,
            password=password,
            otp_secret=otp_secret,
            cookie_path=cookie_path,
            logger=logger,
        )
        if state.ok:
            return
        errors = {"base": state.detail}


async def _check_server(session: SetupSession) -> None:
    """
    Confirm the music server is reachable before anything depends on it.

    Configured is not reachable, and the difference only surfaces later as Alexa
    answering with silence, so it is worth one search up front.

    :param session: The setup session driving the flow.
    """
    if not subsonic.configured():
        await _halt(
            session,
            "check_server",
            "No music server is configured. Set its URL, username and password "
            "on the options page, then run setup again.",
            "server_missing",
        )
    session.progress("check_server", text="Checking your music server...")
    result = await asyncio.to_thread(setup_ops.probe_music_server)
    if not result.ok:
        await _halt(session, "check_server", result.detail, "server_unreachable")


async def _check_endpoint(session: SetupSession, public_base: str) -> None:
    """
    Prove Amazon can reach this service before a skill is pointed at it.

    Skipped once a signed request from Amazon has been seen or the check has
    already passed: re-running it on a working install is a slow no-op.

    :param session: The setup session driving the flow.
    :param public_base: The public https base URL Amazon will call.
    """
    if setup_steps._endpoint_done(store.load()):
        return
    session.progress("check_endpoint", text="Checking the public endpoint...")
    result = await asyncio.to_thread(setup_ops.check_endpoint, public_base)
    if not result.ok:
        # The check rows name the layer that failed (DNS, TLS, the POST body),
        # which is the whole diagnostic value, so they are folded into the note.
        detail = result.detail + _rows_summary(result.rows)
        await _halt(session, "check_endpoint", detail, "endpoint_unreachable")


async def _connect_amazon(session: SetupSession) -> None:
    """
    Connect the Amazon developer account, if it is not connected already.

    Collects the Login with Amazon credentials, opens Amazon's consent page as
    an external step, and resumes when this provider's own redirect handler has
    completed the exchange -- watched here by polling ``connected()`` rather than
    by a callback, because Amazon redirects to the registered developer URL, not
    to the flow's callback.

    :param session: The setup session driving the flow.
    """
    if smapi_rest.connected():
        return

    errors: dict[str, str] | None = None
    while True:
        submitted = await session.form(
            _credential_entries(), step_id="amazon", errors=errors, last_step=False
        )
        begin = await asyncio.to_thread(
            setup_ops.begin_amazon_link,
            str(submitted.get(CONF_LWA_CLIENT_ID) or ""),
            str(submitted.get(CONF_LWA_CLIENT_SECRET) or ""),
        )
        if not begin.ok:
            # begin_amazon_link returns the failure as its detail; show it as a
            # base error on the same form so the credentials can be corrected.
            errors = {"base": begin.detail}
            continue
        try:
            await session.external_until(
                _wait_connected(session),
                begin.detail,
                step_id="amazon_login",
                expires_in=setup_ops.CONSENT_TTL,
            )
        except StepExpiredError:
            # The consent window closed without an approval, or Amazon never
            # redirected back within the deadline. Re-offer the credentials form
            # rather than aborting the whole flow.
            errors = {"base": "The Amazon consent was not completed in time. "
                              "Try again."}
            continue
        if smapi_rest.connected():
            return
        errors = {"base": "Amazon did not complete the connection. Try again."}


async def _provision(
    session: SetupSession, *, alias: str, public_base: str, vendor: str
) -> None:
    """
    Create the skill and its five catalogs, skipping whatever already exists.

    ``provision`` is the same idempotent operation the options page runs: it
    returns early for a skill already recorded and reuses catalogs by title, so
    a run that stops partway resumes cleanly on the next pass.

    :param session: The setup session driving the flow.
    :param alias: The skill invocation name.
    :param public_base: The public https base URL the skill points at.
    :param vendor: The Amazon vendor id, empty unless the account has more than one.
    """
    session.progress(
        "provision", text="Creating the skill and catalogs on Amazon..."
    )
    result = await asyncio.to_thread(
        setup_ops.provision, alias=alias, public_base=public_base, vendor=vendor
    )
    if not result.ok:
        await _halt(session, "provision", result.detail, "provision_failed")


async def _upload(session: SetupSession) -> None:
    """
    Upload the library to Amazon, streaming progress as it goes.

    ``run_upload`` reports a phase and a fraction throughout; those are bridged
    onto the flow's progress step from the worker thread. ``cycle_after`` re-binds
    the skill once the upload lands, because an upload silently unbinds the
    provider slot and enablement has to follow it.

    :param session: The setup session driving the flow.
    """
    session.progress("upload", text="Uploading your library to Amazon...", pct=0.0)

    def bridge(text: str, fraction: float | None) -> None:
        # Called on the upload's worker thread; hop back to the loop thread,
        # where publishing a step (signal_event) is safe. The phase text is
        # passed through live, so no setup_flow.upload.progress_text translation
        # is defined -- one would clobber this dynamic text with a static string.
        session.mass.loop.call_soon_threadsafe(
            session.progress, "upload", text, fraction
        )

    result = await asyncio.to_thread(
        setup_ops.run_upload,
        progress=bridge,
        cycle_after=True,
        mass=session.mass,
        loop=session.mass.loop,
    )
    if not result.ok:
        detail = result.detail + _rows_summary(result.rows)
        await _halt(session, "upload", detail, "upload_failed")


async def _apply(session: SetupSession, *, note: str | None = None) -> None:
    """
    Confirm and apply, reloading the provider on the collected state.

    ``finish`` reloads the instance, which re-runs the provider's own start-up
    (login, discovery, serving the endpoint). That can fail on a decayed Amazon
    push session even though provisioning succeeded, so the failure is caught and
    re-offered rather than aborting the flow: the provisioning is already saved,
    and the operator can retry the reload or close the wizard.

    :param session: The setup session driving the flow.
    :param note: The confirmation text, defaulting to the provisioning wording.
    """
    errors: dict[str, str] | None = None
    default_note = (
        "Provisioning is complete. Applying will reload the Alexa provider so "
        "the changes take effect.")
    while True:
        await session.form(
            [_note(note or default_note, "apply_note")],
            step_id="apply",
            errors=errors,
            last_step=True,
        )
        try:
            await session.finish({})
            return
        except SetupFlowError as err:
            errors = {"base": str(err) or "Applying the changes failed."}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


async def _wait_connected(session: SetupSession) -> None:
    """
    Resolve once the Amazon developer account is connected.

    Polls ``connected()`` off the loop; the surrounding ``external_until`` bounds
    the wait with its own deadline, so this loop needs no timeout of its own.

    :param session: The setup session driving the flow.
    """
    while not await asyncio.to_thread(smapi_rest.connected):
        await asyncio.sleep(_CONNECT_POLL_SECONDS)


async def _halt(
    session: SetupSession, step_id: str, detail: str, reason: str
) -> None:
    """
    Show a prerequisite failure with Amazon's own words, then abort.

    A form rather than a bare abort, because the abort reason is a translated
    slug and would drop the specific detail (which layer failed, what Amazon
    said). The note carries that; acknowledging it ends the flow.

    :param session: The setup session driving the flow.
    :param step_id: The step slug the failure belongs to.
    :param detail: The human-readable failure text to show inline.
    :param reason: The abort reason slug, resolved from the translations.
    """
    await session.form(
        [_note(detail, f"{step_id}_detail")],
        step_id=step_id,
        errors={"base": reason},
        last_step=True,
    )
    raise AbortFlow(reason)


def _credential_entries() -> list[ConfigEntry]:
    """Return the Login with Amazon credential fields for the connect step.

    Labels are set inline as well as in strings.json: the frontend prefers the
    translation, but the inline value keeps construction valid on older
    music_assistant_models where label has no default.
    """
    return [
        ConfigEntry(
            key=CONF_LWA_CLIENT_ID,
            type=ConfigEntryType.STRING,
            label="Login with Amazon client ID",
            required=True,
        ),
        ConfigEntry(
            key=CONF_LWA_CLIENT_SECRET,
            type=ConfigEntryType.SECURE_STRING,
            label="Login with Amazon client secret",
            required=True,
        ),
    ]


def _note(text: str, key: str) -> ConfigEntry:
    """Return a read-only label entry carrying inline text into a form step."""
    return ConfigEntry(
        key=key, type=ConfigEntryType.LABEL, label=text, required=False
    )


def _rows_summary(rows: list[dict]) -> str:
    """Render per-item result rows into a short appended block, or nothing."""
    lines = []
    for row in rows:
        name = row.get("kind") or row.get("name") or ""
        detail = row.get("detail") or row.get("note") or ""
        mark = "ok" if row.get("ok") else "failed"
        lines.append(f"\n  {name}: {mark}, {detail}".rstrip(", "))
    return "".join(lines)
