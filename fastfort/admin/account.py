"""The signed-in person's own page: who they are, and their own password.

Until this existed an administrator could set anybody's password *except* by
asking for their own: the only way to change it was to open the user model's
list, find their own row and edit it like a stranger's -- which a deployment
that does not register the user model could not do at all, and which a
deployment with `allow_superuser_password_change=False` made read-only for the
very person it was meant to protect. Every admin this one is measured against
has a "change my password" page; Django's has been at `/password_change/` since
0.96.

Two things differ from editing a user row, and both are the point:

*The current password is asked for.* A session left open on a shared screen
must not be enough to take the account over for good.

*The session survives the change.* The cookie carries a stamp derived from the
password hash, so a new hash signs out every device -- which is what you want
for every device except the one that just made the change. That one is issued a
fresh cookie in the same response.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from markupsafe import Markup

from fastfort.auth import totp
from fastfort.auth.passwords import validate_password, verify_password
from fastfort.core.exceptions import SecurityError, ValidationError

from .protection import PASSWORD_REFUSED
from .security import set_csrf_cookie, set_session_cookie

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import APIRouter

    from fastfort.auth.service import AdminAuth
    from fastfort.core.app import FastFort
    from fastfort.i18n import Translator

    from .messages import Messages

__all__ = ["AccountViews", "register_account_routes"]


@dataclass(frozen=True, slots=True)
class AccountViews:
    """What the account routes borrow from the site router.

    Passed in as one object rather than re-implemented: the shell's context, the
    page renderer that clears the message cookie, the CSRF check and the
    redirect with a notice all have exactly one correct version, and it lives in
    `site.py`.
    """

    fort: FastFort
    auth: AdminAuth
    notices: Messages
    base_context: Callable[[Request, str | None], dict[str, Any]]
    page: Callable[[Request, str, dict[str, Any]], HTMLResponse]
    redirect: Callable[..., RedirectResponse]
    verify_csrf: Callable[[Request], Awaitable[None]]
    translator_for: Callable[[Request], Translator]


def register_account_routes(router: APIRouter, views: AccountViews) -> None:
    """Attach `/account` and `/account/password` to the gated router.

    Must run before the model routes are declared: `/{model_key}/` would
    otherwise be tried first, and a project with a model keyed `account` would
    find its list where this page should be -- or, worse, this page where its
    list should be. Registered first, the literal path wins.
    """
    fort, auth = views.fort, views.auth
    settings = fort.settings
    account_url = f"{settings.admin.url}/account"
    # A secret being enrolled travels in a signed cookie until a code proves the
    # phone has it. Written to the account before that, a person who closed the
    # tab halfway would be locked out by a second factor they never finished
    # setting up.
    setup = URLSafeTimedSerializer(settings.secret_key.get_secret_value(), salt=_SETUP_SALT)

    def render(
        request: Request,
        *,
        errors: dict[str, list[str]] | None = None,
        status_code: int = 200,
        code_error: str = "",
    ) -> HTMLResponse:
        translate = views.translator_for(request)
        user = request.scope.get("fastfort_user")
        config = fort.user_config
        enrolling = _read_setup(setup, request) if config.supports_two_factor else ""
        context = views.base_context(request, None) | {
            "page_title": translate("Your account"),
            "breadcrumbs": ({"label": translate("Your account"), "url": None},),
            "identity": config.identity_of(user) if user is not None else "",
            "password_url": f"{account_url}/password",
            "password_refusal": (
                "" if settings.auth.allow_password_change else translate(PASSWORD_REFUSED)
            ),
            "password_min_length": settings.auth.password_min_length,
            "errors": errors or {},
            "two_factor": _two_factor_context(
                fort, user, enrolling, account_url=account_url, translate=translate
            ),
            "code_error": code_error,
        }
        response = views.page(request, "account.html", context)
        response.status_code = status_code
        return response

    @router.get("/account", response_class=HTMLResponse, name="fastfort:account")
    async def account(request: Request) -> HTMLResponse:
        return render(request)

    @router.post("/account/password", name="fastfort:account-password")
    async def change_password(request: Request) -> Any:
        translate = views.translator_for(request)
        try:
            await views.verify_csrf(request)
        except SecurityError as exc:
            return views.redirect(
                account_url, views.notices.danger(exc.translate_with(translate)[0])
            )

        # Checked on the POST as well as hidden on the page: a refusal that only
        # removes the form is a refusal a crafted request walks straight past.
        if not settings.auth.allow_password_change:
            return views.redirect(account_url, views.notices.danger(translate(PASSWORD_REFUSED)))

        user = request.scope["fastfort_user"]
        config = fort.user_config
        form = await request.form()
        current = str(form.get("current_password") or "")
        new = str(form.get("new_password") or "")
        confirm = str(form.get("confirm_password") or "")

        errors: dict[str, list[str]] = {}
        # Argon2 runs whatever the other fields say, so a wrong current password
        # costs the same as a right one and the page is no timing oracle for it.
        if not verify_password(current, config.password_hash_of(user)):
            errors["current_password"] = [translate("That is not your current password.")]
        if new != confirm:
            errors["confirm_password"] = [translate("The two new passwords do not match.")]
        if new and new == current:
            errors["new_password"] = [translate("Choose a password you are not already using.")]
        if "new_password" not in errors:
            try:
                validate_password(
                    new, settings.auth, identity=config.identity_of(user), translate=translate
                )
            except ValidationError as exc:
                errors["new_password"] = list(exc.field_errors.get("password", [exc.message]))
        if errors:
            # 400 so a script driving the form can tell a refusal from a page.
            return render(request, errors=errors, status_code=400)

        await auth.set_password(user, new)

        response = views.redirect(
            account_url, views.notices.success(translate("Your password has been changed."))
        )
        # The new hash moved the stamp, which signed out every session this
        # account had -- including this one. Re-issued here so the person who
        # made the change is the one person it does not sign out.
        set_session_cookie(
            response,
            auth.sessions.issue(
                user_id=getattr(user, config.id_field),
                password_hash=config.password_hash_of(user),
            ),
            settings,
        )
        # Rotated for the same reason sign-in rotates it: this is a new session.
        set_csrf_cookie(response, auth.csrf.issue(), settings, auth.csrf.cookie_name)
        return response

    async def guarded(request: Request) -> tuple[Any, Any] | RedirectResponse:
        """CSRF, the deployment's refusal, and a user model that can hold it."""
        translate = views.translator_for(request)
        try:
            await views.verify_csrf(request)
        except SecurityError as exc:
            return views.redirect(
                account_url, views.notices.danger(exc.translate_with(translate)[0])
            )
        if not fort.user_config.supports_two_factor:
            return views.redirect(account_url)
        # The same deployment switch as the password. A public demo whose
        # visitors could turn on a second factor for the shared account would
        # lock out every visitor after the first.
        if not settings.auth.allow_password_change:
            return views.redirect(account_url, views.notices.danger(translate(PASSWORD_REFUSED)))
        return request.scope["fastfort_user"], translate

    @router.post("/account/two-factor/start", name="fastfort:two-factor-start")
    async def two_factor_start(request: Request) -> Any:
        checked = await guarded(request)
        if isinstance(checked, RedirectResponse):
            return checked
        response = views.redirect(f"{account_url}#two-factor")
        security = settings.security
        response.set_cookie(
            _SETUP_COOKIE,
            setup.dumps(totp.new_secret()),
            max_age=_SETUP_TTL,
            path=security.cookie_path,
            domain=security.cookie_domain,
            secure=security.cookie_secure,
            httponly=True,
            samesite=security.cookie_samesite,
        )
        return response

    @router.post("/account/two-factor/confirm", name="fastfort:two-factor-confirm")
    async def two_factor_confirm(request: Request) -> Any:
        checked = await guarded(request)
        if isinstance(checked, RedirectResponse):
            return checked
        user, translate = checked
        secret = _read_setup(setup, request)
        if not secret:
            return views.redirect(
                account_url,
                views.notices.danger(translate("The set-up expired. Start it again.")),
            )
        code = str((await request.form()).get("code") or "")
        counter = totp.verify(secret, code)
        account_key = str(getattr(user, fort.user_config.id_field))
        if counter is None or not auth.used_codes.accept(account_key, counter):
            return render(
                request,
                status_code=400,
                code_error=translate(
                    "That code is not right. Check the time on your phone, and try again."
                ),
            )

        await auth.set_totp_secret(user, secret)
        response = views.redirect(
            account_url,
            views.notices.success(translate("Two-step verification is on.")),
        )
        response.delete_cookie(
            _SETUP_COOKIE,
            path=settings.security.cookie_path,
            domain=settings.security.cookie_domain,
        )
        return response

    @router.post("/account/two-factor/disable", name="fastfort:two-factor-disable")
    async def two_factor_disable(request: Request) -> Any:
        checked = await guarded(request)
        if isinstance(checked, RedirectResponse):
            return checked
        user, translate = checked
        password = str((await request.form()).get("current_password") or "")
        # The password, not a code: the reason to turn this off is usually a
        # lost phone, and asking for a code from the phone that was lost is a
        # door with the key locked inside.
        if not verify_password(password, fort.user_config.password_hash_of(user)):
            return views.redirect(
                f"{account_url}#two-factor",
                views.notices.danger(translate("That is not your current password.")),
            )
        await auth.set_totp_secret(user, None)
        return views.redirect(
            account_url, views.notices.warning(translate("Two-step verification is off."))
        )


#: The enrolment cookie: its name, its signature's domain, and its lifetime.
_SETUP_COOKIE = "ff_two_factor_setup"
_SETUP_SALT = "fastfort.admin.two-factor-setup"
_SETUP_TTL = 600


def _read_setup(setup: URLSafeTimedSerializer, request: Request) -> str:
    raw = request.cookies.get(_SETUP_COOKIE)
    if not raw:
        return ""
    try:
        value = setup.loads(raw, max_age=_SETUP_TTL)
    except (BadSignature, Exception):
        return ""
    return value if isinstance(value, str) else ""


def _two_factor_context(
    fort: FastFort, user: Any, enrolling: str, *, account_url: str, translate: Translator
) -> dict[str, Any] | None:
    """What the second-factor card shows, or None when the model cannot hold one."""
    config = fort.user_config
    if not config.supports_two_factor or user is None:
        return None
    context: dict[str, Any] = {
        "enabled": bool(config.totp_secret_of(user)),
        "start_url": f"{account_url}/two-factor/start",
        "confirm_url": f"{account_url}/two-factor/confirm",
        "disable_url": f"{account_url}/two-factor/disable",
        "allowed": fort.settings.auth.allow_password_change,
        "secret": "",
        "qr": "",
        "uri": "",
    }
    if enrolling and not context["enabled"]:
        issuer = fort.settings.auth.totp_issuer or fort.settings.project_name
        uri = totp.provisioning_uri(enrolling, account=config.identity_of(user), issuer=issuer)
        context |= {
            # Grouped in fours, the way every app's "enter a key" screen asks
            # for it, so a person typing it can keep their place.
            "secret": " ".join(enrolling[i : i + 4] for i in range(0, len(enrolling), 4)),
            "qr": Markup(totp.qr_svg(uri)),  # noqa: S704 -- segno's own SVG, no user input
            "uri": uri,
        }
    return context
