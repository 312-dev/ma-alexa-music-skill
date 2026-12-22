"""The one button that turns live updates on.

Everything else about push is framework-free and tested. This file is not: it
needs Music Assistant's webserver and its authentication helper, so it is kept
as thin as it can be and holds no logic worth testing in isolation.

The flow is deliberately the one Music Assistant's own alexa provider uses,
step for step: an ACTION entry in the provider settings opens a popup,
`AuthenticationHelper` waits for it to come back, and alexapy's `AlexaProxy`
serves Amazon's real login pages through a route on MA's webserver so a captcha
or a two-factor prompt can be answered by hand.

Two reasons to copy it rather than invent something. It is a flow the operator
has already met if they have ever set up the upstream alexa provider, and
proxying Amazon's login is genuinely hard to get right, so the fewer novel
parts the better.

Where this diverges from upstream is the point of the whole exercise. MA's
provider finishes by saving the cookie and discards `login.access_token`.
That token is the only thing that can authorise a push stream, and it exists
precisely because the proxy walked the PKCE pages to get it, so here it is
handed to `PushAuth` to be registered and kept.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from . import alexapy_compat, push_auth

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.setup_flow import SetupSession

# Route base on MA's webserver, live only for the duration of one sign-in. The
# proxy rewrites Amazon's URLs to point at this, so it keeps its trailing slash;
# the flow id is appended per sign-in so two flows cannot share a route. What is
# registered is one wildcard under it (any method), matching every page beneath.
PROXY_PATH = "/ma_alexa/auth/proxy/"

# What the browser is shown once the proxy has captured the session. The flow is
# resumed separately, server side, by fetching the setup session's callback_url.
_SUCCESS_HTML = (
    "<html><body><h2>Signed in.</h2>"
    "<p>Live updates are connecting. You can close this window.</p>"
    "</body></html>"
)


# Amazon serves one page holding two forms, and which panel is expanded is
# decided by its own JavaScript from the path. alexapy starts the login at
# `/ap/register`, so an existing customer is shown "Create account" first.
#
# That is not merely untidy. alexapy's autofill matches inputs by `name`, and
# both forms have inputs named `email` and `password`, so the account password
# is filled into the *create account* form as well. The primary button on that
# panel then reads CREATE YOUR AMAZON ACCOUNT, and pressing it is a plausible
# thing for someone to do when it is the only button on screen.
REGISTER_FORM = "ap_register_form"
SIGNIN_PATH = "/ap/signin"


async def _prefer_signin_page(proxy: Any, login: Any, logger: Any) -> None:
    """Start the login on the sign-in panel, and defuse the other one.

    Two independent measures, because the first cannot be verified from here.
    Which panel Amazon expands is chosen client side, so a server-side fetch of
    either path returns the same markup and proves nothing; only a browser can
    settle it. The second measure therefore has to stand on its own.

    1. Point the proxy at `/ap/signin` rather than `/ap/register`, carrying the
       PKCE query across unchanged. The query is what makes this an
       authorization request at all: yarl's `with_path` drops it, and losing it
       turns the whole flow into an ordinary sign-in that mints no token.

    2. Empty the create-account form on every page that has one, so the
       password is not sitting in it whichever panel opens. Nothing is removed:
       deleting the form outright would be tidier and would also break the
       script that toggles between the two.
    """
    from yarl import URL

    try:
        start = URL(str(login.start_url))
        await proxy.change_host_url(
            start.with_path(SIGNIN_PATH).with_query(start.query)
        )
    except Exception as err:  # noqa: BLE001 - a nicer landing page is optional
        logger.debug("could not redirect the login page: %s", type(err).__name__)

    # change_host_url resets stored data, so alexapy's autofill is put back
    # rather than assumed to have survived, and ours is added after it: dicts
    # preserve insertion order, so this runs on the filled html and not before.
    existing = dict(getattr(proxy, "modifiers", {}) or {})
    existing.setdefault("autofill", _noop)
    existing["ma_alexa_clear_register_form"] = _clear_register_form
    proxy.modifiers = existing


def _noop(html: str) -> str:
    return html


def _clear_register_form(html: str) -> str:
    """Take the prefilled credentials back out of the create-account form."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover - bs4 arrives with alexapy
        return html

    if REGISTER_FORM not in html:
        return html
    try:
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id=REGISTER_FORM)
        if form is None:
            return html
        for tag in form.find_all("input"):
            if tag.get("name") in ("email", "password", "customerName"):
                tag["value"] = ""
        return str(soup)
    except Exception:  # noqa: BLE001 - never break the login over cosmetics
        return html


async def sign_in(
    session: SetupSession,
    mass: MusicAssistant,
    auth: push_auth.PushAuth,
    *,
    url: str,
    email: str,
    password: str,
    otp_secret: str,
    cookie_path: str,
    logger: Any,
) -> push_auth.AuthState:
    """Run the interactive Amazon sign-in in a setup flow and keep what it makes.

    Driven by a Music Assistant setup session: the proxied Amazon login opens as
    the session's external step, and the session resumes when the proxy has
    captured the credentials. This is the 2.10 replacement for the old
    ``AuthenticationHelper`` (removed that release), which an options-page action
    could once use to open a browser and wait; only a setup flow can now.

    Returns the resulting state rather than raising, because the caller renders
    it into the flow and an operator needs to be told what to do next, not handed
    a traceback.
    """
    try:
        import aiohttp
        from aiohttp import web
        from alexapy import AlexaLogin, AlexaProxy
        from music_assistant.models.setup_flow import StepExpiredError
    except ImportError as err:  # pragma: no cover - hard dependencies
        return push_auth.AuthState(
            detail=f"The sign-in dependencies are missing: {err}",
            needs_login=True)

    def _build(secret: str) -> Any:
        return AlexaLogin(
            url=url or "amazon.com",
            email=email,
            password=password,
            otp_secret=secret,
            outputpath=lambda path: path,
            # The default, restated because it is load-bearing. It is what
            # points the login at the PKCE pages that mint the token; without
            # it this whole flow would end with a cookie and nothing else.
            oauth_login=True,
        )

    # A bad two-factor seed raises out of the constructor, before any of the
    # error handling below is in scope, and pyotp's message ("Non-base32 digit
    # found") names the symptom and nothing an operator can act on.
    #
    # An unusable seed is also not a reason to refuse to sign in. The proxy
    # puts Amazon's real pages in front of a person, so a six digit code can
    # simply be typed; the seed only exists to save them that. So the failure
    # is downgraded to signing in without it.
    try:
        login = _build(otp_secret)
    except Exception as err:  # noqa: BLE001 - reported, not raised
        logger.info(
            "the saved two-factor secret is not a valid TOTP seed (%s); "
            "signing in without it, so Amazon will ask for a code",
            type(err).__name__)
        try:
            login = _build("")
        except Exception as build_err:  # noqa: BLE001
            return push_auth.AuthState(
                detail=f"Could not start the sign-in: {build_err}",
                needs_login=True,
            )

    base = mass.webserver.base_url.rstrip("/")
    # Scope the route to this flow so two sign-ins cannot share it, matching the
    # built-in Alexa provider's setup flow.
    proxy_path = f"{PROXY_PATH}{session.flow_id}/"
    proxy_url = f"{base}{proxy_path}"
    proxy = AlexaProxy(login, proxy_url)
    await _prefer_signin_page(proxy, login, logger)
    finished = False

    async def handler(request: web.Request) -> Any:
        nonlocal finished
        response = await proxy.all_handler(request)
        if "Successfully logged in" in getattr(response, "text", ""):
            finished = True
            # The proxy has captured the credentials onto `login`. Resume the
            # flow by fetching the session's callback_url server side, and hand
            # the browser a plain success page. (The old code redirected the
            # browser to a helper callback that auto-closed the popup; a setup
            # session has no such page, so the resume is done here instead and
            # the operator simply closes the window.)
            async with aiohttp.ClientSession() as http:
                with contextlib.suppress(Exception):
                    await http.get(session.callback_url)
            return web.Response(text=_SUCCESS_HTML, content_type="text/html")
        return response

    # One wildcard route, any method. Amazon's login is not two URLs: a
    # two-factor challenge lands on /ap/cvf/verify, a captcha somewhere else
    # again, and each unregistered path is a 404 in the middle of a sign-in that
    # was otherwise working. register_dynamic_route returns its own unregister.
    unregister = mass.webserver.register_dynamic_route(f"{proxy_path}*", handler)
    try:
        # Opens proxy_url in the operator's browser and returns once the handler
        # above has fetched callback_url. The deadline bounds a sign-in that is
        # begun and then abandoned.
        await session.external(proxy_url, step_id="push_login", expires_in=300)

        if not await login.test_loggedin():
            await push_auth.close_quietly(login)
            return push_auth.AuthState(
                detail="Amazon did not complete the sign-in. Nothing changed.",
                needs_login=True,
            )

        # Save the session too. It is the same file the REST side already
        # reads, so a sign-in done for push also refreshes the credentials
        # everything else runs on, and an expiring cookie stops being a second
        # thing the operator has to think about.
        await alexapy_compat.save_cookies(login, cookie_path)

        state_ok = await auth.adopt(login)
        if not state_ok:
            # The login itself worked; only the push registration did not. The
            # cookie above is still worth keeping, so the login is not closed.
            logger.info("signed in, but live updates could not be registered")
        return auth.state
    except StepExpiredError:
        # The external step's deadline passed with no success: the operator
        # closed the window or never finished.
        await push_auth.close_quietly(login)
        return push_auth.AuthState(
            detail="The Amazon sign-in was not completed in time.",
            needs_login=True)
    except Exception as err:  # noqa: BLE001 - rendered, not raised
        await push_auth.close_quietly(login)
        logger.debug("sign-in failed: %s", type(err).__name__)
        return push_auth.AuthState(
            detail=f"Sign-in failed: {err}", needs_login=True)
    finally:
        if not finished:
            logger.debug("sign-in ended without a success page")
        with contextlib.suppress(Exception):
            unregister()
