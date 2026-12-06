"""The bell: `/notifications`, and the two forms that mark things read.

The service is `fastfort.auth.notifications`; this is only its pages. Every
route answers 404 when notifications are off -- a project that never enabled
them has no such page, rather than a page that explains it is disabled.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fastfort.core.exceptions import SecurityError
from fastfort.i18n import translatable

from .messages import Messages
from .security import safe_next_url

if TYPE_CHECKING:
    from fastapi import APIRouter

    from .account import AccountViews

__all__ = ["load_inbox", "register_notification_routes"]


def load_inbox(fort: Any) -> Any:
    """A router dependency putting the bell's contents on the request scope.

    After the gate, so the user is known. Pages only: a form post redirects and
    a JSON endpoint draws no bell, and neither should pay the bell's query.
    """

    async def dependency(request: Request) -> None:
        service = fort.notifications
        if service is None or request.method != "GET":
            return
        if request.headers.get("x-fastfort-partial"):
            return
        request.scope["fastfort_inbox"] = await service.inbox(request.scope.get("fastfort_user"))

    return dependency


def register_notification_routes(router: APIRouter, views: AccountViews) -> None:
    """Attach `/notifications` and its forms. Before the model routes, like
    `/account`, so a model keyed `notifications` cannot shadow it."""
    fort = views.fort
    admin_url = fort.settings.admin.url.rstrip("/")
    here = f"{admin_url}/notifications"

    def service() -> Any:
        if fort.notifications is None:
            raise HTTPException(status_code=404)
        return fort.notifications

    async def refused(request: Request) -> RedirectResponse | None:
        """A stale tab's form, answered with a sentence and the page back.

        Handled rather than raised, as every other admin form does: a stale
        token is the common cause, and a traceback is the wrong answer to it.
        """
        try:
            await views.verify_csrf(request)
        except SecurityError as exc:
            message, _ = exc.translate_with(views.translator_for(request))
            return views.redirect(here, views.notices.danger(message))
        return None

    @router.get("/notifications", response_class=HTMLResponse, name="fastfort:notifications")
    async def notifications_page(request: Request) -> HTMLResponse:
        notes = await service().page_for(request.scope["fastfort_user"])
        translate = views.translator_for(request)
        context = views.base_context(request, None) | {
            "page_title": translate("Notifications"),
            "notes": notes,
            "notifications_current": True,
        }
        return views.page(request, "notifications.html", context)

    @router.post("/notifications/read", name="fastfort:notifications-read")
    async def mark_all(request: Request) -> RedirectResponse:
        if (stale := await refused(request)) is not None:
            return stale
        changed = await service().mark_all_read(request.scope["fastfort_user"])
        form = await request.form()
        back = safe_next_url(str(form.get("next", "")), fallback=here)
        if not changed:
            return views.redirect(back)
        translate = views.translator_for(request)
        return views.redirect(back, Messages.success(translate(translatable("All caught up."))))

    @router.post("/notifications/{note_id}/open", name="fastfort:notification-open")
    async def open_one(request: Request, note_id: str) -> RedirectResponse:
        """Mark it read and follow it.

        A form post rather than a link, because a GET that changes state is
        one a link prefetcher -- or a mail client scanning for safety -- would
        fire on its own. The destination is checked like a `next` parameter:
        a notification can only send someone to a page on this site, so one
        built from user-supplied text cannot become an open redirect.
        """
        if (stale := await refused(request)) is not None:
            return stale
        url = await service().open(request.scope["fastfort_user"], note_id)
        if url is None:
            raise HTTPException(status_code=404)
        return views.redirect(safe_next_url(url, fallback=here))
