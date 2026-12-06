"""Error pages for people, under the admin's prefix.

An `HTTPException` in FastAPI answers `{"detail": "Not Found"}` whatever asked
for it. For an API that is right. For an administrator who followed a stale
bookmark to a deleted row it was a screen of raw JSON with no way back -- the
admin's own 404s looked like the server had crashed.

So a request under the admin's prefix that asked for HTML gets a page; every
other request, and every status this does not draw, goes to whichever handler
was there before. Exception handlers are application-wide in Starlette, so this
is careful about what it is not responsible for: a project's own routes keep
their JSON, and a project's own handler keeps working for everything outside
the admin.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from fastfort._version import __version__
from fastfort.i18n import Translator, is_rtl, negotiate_language, translatable
from fastfort.ui.renderer import Renderer
from fastfort.ui.theming import Theme

from .security import LANGUAGE_COOKIE

if TYPE_CHECKING:
    from fastapi import FastAPI, Request

    from fastfort.core.settings import FastFortSettings

__all__ = ["install_error_pages"]

#: The statuses worth a page, and what the page says. 404 and 403 are what a
#: person can reach by following a link; anything else is a bug or a client
#: that is not a browser, and the default answer serves both better.
_PAGES = {
    404: (
        translatable("Page not found"),
        translatable("Nothing is here. It may have been deleted, or the address may be mistyped."),
    ),
    403: (translatable("Not allowed"), translatable("Your account cannot open this page.")),
}


def install_error_pages(app: FastAPI, settings: FastFortSettings) -> None:
    """Answer the admin's 404s and 403s with a page when a browser asked."""
    prefix = settings.admin.url.rstrip("/") + "/"
    static_url = f"{settings.admin.url}/static/{__version__}"
    renderer = Renderer(settings)
    previous = app.exception_handlers.get(StarletteHTTPException, http_exception_handler)

    async def handler(request: Request, exc: Exception) -> Any:
        assert isinstance(exc, StarletteHTTPException)
        wanted = exc.status_code in _PAGES and "text/html" in request.headers.get("accept", "")
        if not (wanted and (request.url.path + "/").startswith(prefix)):
            # A project's handler may be sync or async; Starlette allows both.
            answer = previous(request, exc)
            return await answer if inspect.isawaitable(answer) else answer

        translate = Translator(
            negotiate_language(
                chosen=request.cookies.get(LANGUAGE_COOKIE),
                configured=settings.ui.language,
                accept=request.headers.get("accept-language", ""),
            ),
            project_dir=settings.ui.locale_dir,
        )
        heading, explanation = _PAGES[exc.status_code]
        theme = Theme.from_settings(settings.ui)
        body = renderer.render(
            "error.html",
            settings=settings,
            theme=theme,
            _=translate,
            language=translate.language,
            text_direction="rtl" if is_rtl(translate.language) else "ltr",
            stylesheets=theme.stylesheets(static_url),
            static_url=static_url,
            version=__version__,
            status_code=exc.status_code,
            heading=translate(heading),
            explanation=translate(explanation),
            home_url=f"{settings.admin.url}/",
        )
        return HTMLResponse(body, status_code=exc.status_code, headers=exc.headers)

    app.add_exception_handler(StarletteHTTPException, handler)
