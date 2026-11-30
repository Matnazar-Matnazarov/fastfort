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

    def render(
        request: Request,
        *,
        errors: dict[str, list[str]] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        translate = views.translator_for(request)
        user = request.scope.get("fastfort_user")
        config = fort.user_config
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
            return views.redirect(account_url, views.notices.danger(exc.message))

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
