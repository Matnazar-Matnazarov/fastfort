"""The admin's HTTP surface.

Everything is server-rendered. The list view sorts, searches, filters and
paginates through links and a GET form, so the admin works with JavaScript
disabled and every view is a URL that can be bookmarked or shared.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.datastructures import UploadFile

from fastfort._version import __version__
from fastfort.auth.service import AdminAuth
from fastfort.core.exceptions import (
    AdapterError,
    ObjectNotFound,
    RegistrationError,
    SecurityError,
    ValidationError,
)
from fastfort.core.hooks import Hook
from fastfort.core.registry import default_model_key
from fastfort.i18n import Translator, is_rtl, negotiate_language
from fastfort.spec import Choice, DeletionPlan, FieldType, ListQuery, SortSpec
from fastfort.ui.compression import compress_asset
from fastfort.ui.renderer import Renderer
from fastfort.ui.theming import Theme

from . import hierarchy
from .account import AccountViews, register_account_routes
from .api_tokens import REVOKE_ACTION
from .auth_views import build_auth_router
from .dashboard import Context as DashboardContext
from .export import EXPORT_FORMATS, stream_csv, stream_json, stream_xlsx
from .files import SNIFF_LENGTH, UploadedFile, content_type_for, safe_filename
from .forms import Form
from .importing import (
    ImportFileError,
    Plan,
    RowError,
    build_plan,
    column_hint,
    importable_fields,
    read_table,
    sniff_format,
    template_rows,
)
from .inlines import (
    InlineAdmin,
    InlineSet,
    apply_inline_set,
    bind_inline_set,
    build_inline_set,
)
from .messages import Message, MessageLevel, Messages
from .notifications import load_inbox, register_notification_routes
from .options import DELETE_ACTION, EDIT_ACTION, RESTORE_ACTION, ModelAdmin
from .protection import AccountGuard
from .security import LANGUAGE_COOKIE, make_guard, safe_next_url, set_csrf_cookie
from .values import parse_value, render_value, split_multi
from .widgets import widget_for

if TYPE_CHECKING:
    from fastfort.core.app import FastFort
    from fastfort.core.settings import MediaSettings
    from fastfort.spec import ModelSpec

__all__ = ["build_admin_router"]

STATIC_DIR = Path(__file__).resolve().parent.parent / "ui" / "static"

#: Load order matters: tokens must be declared before anything reads them.
CSS_SHEETS = (
    "00-reset.css",
    "01-tokens.css",
    "02-base.css",
    "03-layout.css",
    "04-components.css",
    "05-admin.css",
    "06-widgets.css",
    "07-dashboard.css",
)

#: Every script this admin will serve. An allow-list, because the route reads a
#: file by a name the request chose.
#:
#: The first two load on every page. The other two are asked for only by a page
#: that renders a field needing them, which is what `_extra_scripts` decides:
#: the map editor and the structured-data editors together are about a third of
#: the front end's weight, and the great majority of admin pages have no
#: geometry, array or hstore column at all.
SCRIPTS = frozenset(
    {
        "boot.js",
        "fastfort.js",
        "fastfort-geo.js",
        "fastfort-data.js",
        "fastfort-richtext.js",
        "fastfort-charts.js",
    }
)

#: The bundle each widget needs, over and above the everyday one.
_WIDGET_SCRIPTS = {
    "geometry": "fastfort-geo.js",
    "tags": "fastfort-data.js",
    "keyvalue": "fastfort-data.js",
    "json": "fastfort-data.js",
    "inet": "fastfort-data.js",
    "mac": "fastfort-data.js",
}

#: Filterable types that ask for a lower and an upper bound rather than a list of
#: values, mapped to the input the two boxes use.
#:
#: A number, a time and a duration all have the same problem an exact-match
#: dropdown cannot solve: nobody filters a price list to exactly 19.99, they
#: filter it to under twenty. Dates are handled separately, above -- they get the
#: same two boxes plus the presets ("this month") that are what a date filter is
#: actually used for, and no equivalent exists for a price.
_BOUNDED_FILTER_TYPES = {
    FieldType.INTEGER: "number",
    FieldType.BIGINT: "number",
    FieldType.FLOAT: "number",
    FieldType.DECIMAL: "number",
    FieldType.MONEY: "number",
    FieldType.TIME: "time",
    # No native control, so the same text box the form's duration field starts
    # as -- and the same `HH:MM:SS` the parser reads.
    FieldType.DURATION: "text",
}

#: Types whose columns are right-aligned with tabular figures, so digits line up.
_NUMERIC_TYPES = frozenset(
    {FieldType.INTEGER, FieldType.BIGINT, FieldType.DECIMAL, FieldType.FLOAT}
)

#: The accent colours the appearance panel offers, as OKLCH hues.
#:
#: Hues rather than hex codes, because the whole palette is derived from one
#: number: picking a swatch moves `--ff-h` and every accent in the interface
#: follows, including the ones dark mode computes at its own lightness. A list of
#: hex values could not do that -- it would fix one shade and leave the other
#: eleven stops of the ramp still pointing at the old hue.
ACCENT_PRESETS: tuple[dict[str, Any], ...] = (
    {"name": "Violet", "hue": 285},
    {"name": "Indigo", "hue": 265},
    {"name": "Blue", "hue": 255},
    {"name": "Sky", "hue": 230},
    {"name": "Teal", "hue": 195},
    {"name": "Green", "hue": 150},
    {"name": "Lime", "hue": 130},
    {"name": "Amber", "hue": 85},
    {"name": "Orange", "hue": 55},
    {"name": "Red", "hue": 25},
    {"name": "Pink", "hue": 0},
    {"name": "Magenta", "hue": 330},
)


@lru_cache(maxsize=1)
def _read_css() -> str:
    """Concatenate the stylesheets once per process.

    Served as one response rather than six, and kept in memory because the files
    ship inside the wheel and never change at runtime.
    """
    css = Path(STATIC_DIR, "css")
    return "\n".join((css / name).read_text(encoding="utf-8") for name in CSS_SHEETS)


@lru_cache(maxsize=2)
def _read_js(name: str) -> str:
    return Path(STATIC_DIR, "js", name).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _read_favicon() -> str:
    return Path(STATIC_DIR, "favicon.svg").read_text(encoding="utf-8")


def _bundled_css(*, debug: bool = False) -> str:
    """The stylesheet, re-read from disk while debugging.

    The cache is right in production -- these files cannot change without a new
    process -- but under `--reload` it means an edit to a stylesheet does nothing
    until the server is restarted, which is a long way to travel to discover
    that a rule was never being served. The response already declares itself
    uncacheable in debug; this is the other half of that promise.
    """
    if debug:
        _read_css.cache_clear()
    return _read_css()


def _bundled_js(name: str = "fastfort.js", *, debug: bool = False) -> str:
    if debug:
        _read_js.cache_clear()
    return _read_js(name)


def build_admin_router(fort: FastFort) -> APIRouter:
    """Build the router that `FastFort.mount` attaches under `admin.url`."""
    settings = fort.settings
    admin_url = settings.admin.url
    # The version is in the path, and it is the whole point of the segment: the
    # bytes behind it are cached for a year, so the URL has to change when they
    # do. It said so in a comment here for three releases while the URL was
    # `/static/fastfort.css` and never changed at all -- which meant an upgrade
    # served new HTML to every browser and CDN still holding yesterday's
    # stylesheet, and the admin arrived with its layout missing.
    static_url = f"{admin_url}/static/{__version__}"
    renderer = Renderer(settings)
    auth = AdminAuth(fort)
    fort.auth = auth
    notices = Messages(settings)

    #: How composite primary keys travel in a URL. A single-column key is just its
    #: value; more than one is joined, which keeps one route shape for both.
    key_separator = "~"

    #: ModelAdmin instances, built once. Instantiating validates the declarations
    #: against the spec, so a typo surfaces here rather than on a request.
    resolved: dict[str, ModelAdmin] = {}

    def admin_for(key: str) -> ModelAdmin:
        if key not in resolved:
            entry = fort.registry.entry_for_key(key)
            spec = fort.backend.introspect(entry.model, key=key)
            resolved[key] = _instantiate(entry.admin, spec)
        return resolved[key]

    # What this deployment allows to be done to an account. Built once, below
    # `admin_for` because it needs it: it holds no state, and every view that
    # touches the user model asks it the same two questions.
    guard = AccountGuard(fort, admin_for)

    def list_url(key: str) -> str:
        return f"{admin_url}/{key}/"

    def translator_for(request: Request) -> Translator:
        """The language for this request.

        An explicit choice wins over the project's configuration, which wins over
        the browser. The browser comes last because a project that configured
        Uzbek should not show English merely because a laptop was bought abroad.
        """
        return Translator(
            negotiate_language(
                chosen=request.cookies.get(LANGUAGE_COOKIE),
                configured=settings.ui.language,
                accept=request.headers.get("accept-language", ""),
            ),
            project_dir=settings.ui.locale_dir,
        )

    def base_context(request: Request, current_key: str | None) -> dict[str, Any]:
        theme = Theme.from_settings(settings.ui)
        user = request.scope.get("fastfort_user")
        translator = translator_for(request)
        return {
            "_": translator,
            "language": translator.language,
            # Arabic reads right to left, and the whole layout follows from this
            # one attribute: the stylesheet is written in logical properties
            # throughout, so the sidebar, the table, the chevrons and every
            # popover turn around without a mirrored rule anywhere.
            "text_direction": "rtl" if is_rtl(translator.language) else "ltr",
            "languages": translator.choices(),
            "current_language": translator.choice,
            "language_url": f"{admin_url}/language",
            "user": user,
            "user_label": _user_label(fort, user),
            "user_identity": _user_identity(fort, user),
            "is_superuser": user is not None and fort.user_config.is_superuser(user),
            "logout_url": f"{admin_url}/logout",
            "account_url": f"{admin_url}/account",
            "csrf_field": auth.csrf.field_name,
            "csrf_token": request.scope.get("fastfort_csrf", ""),
            "settings": settings,
            "theme": theme,
            "stylesheets": theme.stylesheets(static_url),
            "static_url": static_url,
            "admin_url": admin_url,
            "version": __version__,
            "current_key": current_key,
            # `None` when the feature is off, which is all the sidebar checks.
            # No count beside it: that would be one query on every page of the
            # admin to render a number nobody navigates by.
            "favorites_url": f"{admin_url}/favorites" if fort.favorites is not None else None,
            "favorites_current": request.url.path.rstrip("/") == f"{admin_url}/favorites",
            # The bell, when notifications are on: `load_inbox` fetched it after
            # the gate, so this stays a plain read of the scope.
            "notifications_url": (
                f"{admin_url}/notifications" if fort.notifications is not None else None
            ),
            "inbox": request.scope.get("fastfort_inbox"),
            "activity_url": f"{admin_url}/activity" if fort.audit_log is not None else None,
            "activity_current": request.url.path.rstrip("/") == f"{admin_url}/activity",
            "nav": _navigation(fort, list_url),
            # What Ctrl+K searches. Sent with the page rather than fetched on
            # open: it is the sidebar's own contents, a few hundred bytes, and a
            # palette that has to wait for a request before it can answer is a
            # palette people stop reaching for.
            "palette": _palette_entries(fort, list_url, translator),
            "accents": ACCENT_PRESETS,
            "ui_text": _ui_text(translator),
            # Nothing beyond the everyday bundle, unless a view says otherwise.
            # Declared here rather than per page because the renderer runs with
            # StrictUndefined, so a template reading a name one view forgot to
            # set is an error, not an empty loop.
            "extra_scripts": (),
            # A third-party chart library, on the one page that draws charts.
            "chart_script": "",
            "breadcrumbs": (),
            # Only a form opened from a relation field is a popup; every other
            # page gets the shell. Declared here so no template has to guard.
            "popup": False,
            "page_title": settings.project_name,
            "messages": notices.read(request),
            "request": request,
            # Where a language change should return to. The query string is part
            # of it: switching language from a filtered, sorted, paginated list
            # and landing on page one of an unfiltered list is a loss of work.
            "current_path": _current_path(request),
        }

    #: Static assets and the sign-in page stay reachable while signed out.
    public = APIRouter(tags=["fastfort-admin"])

    #: Everything else. The gate is a router-wide dependency rather than a call
    #: inside each view, because a view that forgets to check looks exactly like
    #: one that decided not to.
    router = APIRouter(
        tags=["fastfort-admin"],
        dependencies=[
            Depends(_remember(make_guard(auth, settings), auth)),
            # After the gate, which is what puts the user on the scope.
            Depends(load_inbox(fort)),
        ],
    )

    def _popup_result(
        request: Request,
        renderer_: Renderer,
        base_context_: Any,
        model_key: str,
        key: tuple[Any, ...],
        label: str,
    ) -> HTMLResponse:
        """What a popup returns after saving: the row it just created.

        A page carrying the new value in data attributes, which the script reads
        and hands to the window that opened it before closing. Data attributes
        rather than an inline script, because the admin's CSP is
        `script-src 'self'` with no nonce -- and keeping it that way is worth
        more than the convenience of a one-line `<script>`.
        """
        return HTMLResponse(
            renderer_.render(
                "popup_result.html",
                **base_context_(request, model_key)
                | {
                    "page_title": label,
                    "result_value": key_separator.join(str(part) for part in key),
                    "result_label": label,
                    "result_field": request.query_params.get("_field", ""),
                },
            )
        )

    def persist_csrf(request: Request, response: Response) -> None:
        """Write the CSRF cookie back whenever it does not match the page.

        The gate mints a token when the browser has none, or when the one it
        holds has expired, and puts it on the request scope for the templates.
        Nothing was writing it back, and the cookie is a session cookie -- so
        closing the browser and returning left every form on every page carrying
        a token with no cookie behind it. Each one then failed with "this form is
        missing its security token", and the advice it gives, reload and try
        again, could not help: the reload minted another token and dropped that
        one too. The only way out was to sign out and back in.
        """
        issued = request.scope.get("fastfort_csrf", "")
        if issued and request.cookies.get(auth.csrf.cookie_name) != issued:
            set_csrf_cookie(response, issued, settings, auth.csrf.cookie_name)

    def page(request: Request, template: str, context: dict[str, Any]) -> HTMLResponse:
        """Render a page, then drop the message cookie.

        Cleared here rather than on read, so a banner appears exactly once: one
        that survives a refresh makes people wonder whether they saved twice.
        """
        response = HTMLResponse(renderer.render(template, **context))
        if context.get("messages"):
            notices.clear(response)
        persist_csrf(request, response)
        return response

    def redirect(to: str, *messages: Message) -> RedirectResponse:
        """A 303 carrying feedback for the page that follows.

        303 rather than 302 so the browser follows with GET and the form body
        cannot be resubmitted by a refresh.
        """
        response = RedirectResponse(to, status_code=303)
        notices.queue(response, *messages)
        return response

    async def verify_csrf(request: Request) -> None:
        form = {name: str(value) for name, value in (await request.form()).items()}
        auth.csrf.verify(
            cookie=request.cookies.get(auth.csrf.cookie_name),
            submitted=auth.csrf.token_from(form, dict(request.headers)),
        )

    # -- assets -------------------------------------------------------------

    def asset(request: Request, text: str, media_type: str) -> Response:
        """A static asset, compressed to whatever the browser reads.

        Brotli first, gzip after it, the bytes themselves for anything that asks
        for neither -- and `Vary`, without which a cache in front of this serves
        one browser's Brotli to another browser that cannot read it.

        Both are produced once per process and kept: these files ship in the
        wheel and cannot change while it is running, so this is not per-request
        work. Compression is off in debug, where the files *are* changing and
        the saving is on a request to localhost.
        """
        body, encoding = compress_asset(
            text,
            request.headers.get("accept-encoding", ""),
            enabled=not settings.debug,
        )
        headers = {
            # A year, and `immutable`, because the URL carries the version: these
            # exact bytes can never change behind it, so a browser should not
            # even revalidate. The unversioned paths below are the ones that can
            # go stale, and they say so with `no-cache`.
            #
            # During development auto-reload matters more than caching.
            "Cache-Control": (
                "no-cache" if settings.debug else "public, max-age=31536000, immutable"
            ),
            "Vary": "Accept-Encoding",
        }
        if encoding:
            headers["Content-Encoding"] = encoding
        return Response(body, media_type=media_type, headers=headers)

    def stale(response: Response) -> Response:
        """Mark a response as one that has to be revalidated before it is reused.

        For the addresses that do not carry a version. `no-cache` is not "do not
        store" -- it is "ask me first", which costs one conditional request and
        cannot serve a stylesheet from before an upgrade.
        """
        response.headers["Cache-Control"] = "no-cache"
        return response

    @public.get("/static/{version}/fastfort.css", include_in_schema=False)
    async def stylesheet(request: Request, version: str) -> Response:
        return asset(request, _bundled_css(debug=settings.debug), "text/css")

    @public.get("/static/fastfort.css", include_in_schema=False)
    async def stylesheet_unversioned(request: Request) -> Response:
        """The address every page used before the version moved into the path.

        Kept, and deliberately not cached: a project that overrode `base.html`
        still points here, and this is the one URL whose contents change under
        it. `stale(...)` is what makes that safe -- one conditional request per
        page rather than a day of the wrong stylesheet.
        """
        return stale(asset(request, _bundled_css(debug=settings.debug), "text/css"))

    @public.post("/language", name="fastfort:language")
    async def set_language(request: Request) -> Any:
        """Remember a language choice and return to where the request came from.

        Public, because the sign-in page needs a language too. It changes nothing
        but a display preference, so a CSRF token would be ceremony without a
        threat to answer.
        """
        form = await request.form()
        chosen = negotiate_language(
            chosen=str(form.get("language", "")), configured=settings.ui.language
        )
        target = safe_next_url(str(form.get("next", "")), fallback=f"{admin_url}/")

        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            LANGUAGE_COOKIE,
            chosen,
            max_age=60 * 60 * 24 * 365,
            path=settings.security.cookie_path,
            samesite=settings.security.cookie_samesite,
            secure=settings.security.cookie_secure,
            httponly=False,
        )
        return response

    @public.get("/static/{version}/favicon.svg", include_in_schema=False)
    async def favicon_versioned(request: Request, version: str) -> Response:
        return asset(request, _read_favicon(), "image/svg+xml")

    @public.get("/static/favicon.svg", include_in_schema=False)
    async def favicon(request: Request) -> Response:
        """The default admin icon, for projects that have not supplied one.

        A tab with no icon gets the browser's blank page glyph, which is what
        every other unremarkable tab has -- and an admin is a tab people keep
        open and hunt for. `UISettings.favicon_url` still wins.
        """
        return stale(asset(request, _read_favicon(), "image/svg+xml"))

    @public.get("/static/{version}/js/{name}", include_in_schema=False)
    async def script(request: Request, version: str, name: str) -> Response:
        # An allow-list, not a path join: `name` comes from the URL, and
        # anything that reads a file by a name a request chose is one `..` away
        # from serving the rest of the disk. `version` is never used to find
        # anything -- it is a cache key, and the bytes are whichever ones this
        # process ships.
        if name not in SCRIPTS:
            raise HTTPException(status_code=404, detail="No such script.")
        return asset(request, _bundled_js(name, debug=settings.debug), "text/javascript")

    @public.get("/static/js/{name}", include_in_schema=False)
    async def script_unversioned(request: Request, name: str) -> Response:
        """As above, for a project whose own template still points here."""
        if name not in SCRIPTS:
            raise HTTPException(status_code=404, detail="No such script.")
        return stale(asset(request, _bundled_js(name, debug=settings.debug), "text/javascript"))

    # -- uploaded files -------------------------------------------------------

    @router.get("/media/{path:path}", name="fastfort:media")
    async def media_file(path: str) -> Any:
        """A file uploaded through a file or image field.

        On `router`, not `public`: an upload is a record like any other, gated
        the same way as every other view here -- not a static mount, which has
        no notion of that gate at all.

        `path` is a URL a request chose, not a value FastFort generated, so it is
        resolved and checked against `media.root` rather than trusted outright.
        Without that, "../../etc/passwd" would be a perfectly ordinary thing for
        it to contain.

        The `Content-Type` comes from the file's leading bytes and never from its
        name. This is the same origin the session cookie is scoped to, so a
        response that says `text/html` about a stored file is script running as
        the admin -- and the name is the half of the file an attacker chose.
        `check_upload` already refuses those at the door; this refuses them again
        for anything written before that check existed, or placed in the media
        root by something other than FastFort.

        Everything that is not positively identified as a raster image is served
        as a download. The `nosniff` that makes `text/plain` binding rather than
        advisory is already on every response from `SecurityHeadersMiddleware`,
        so it is not repeated here -- a second copy arrives as the header value
        `nosniff, nosniff`, which is not what any browser is looking for.
        """
        root = settings.media.root.resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(status_code=404, detail="No such file.")

        with target.open("rb") as handle:
            head = handle.read(SNIFF_LENGTH)
        content_type, inline = content_type_for(head)

        return FileResponse(
            target,
            media_type=content_type,
            headers={
                # `filename` run back through `safe_filename`: the stored name
                # reached disk through it, but a file the admin did not write is
                # under no such promise, and a quote or a newline in a header
                # value is how one header becomes two.
                "Content-Disposition": (
                    "inline" if inline else f'attachment; filename="{safe_filename(target.name)}"'
                ),
            },
        )

    # -- the signed-in person's own account ----------------------------------

    # Before every `/{model_key}/` route, so a model keyed "account" cannot
    # shadow it -- see `register_account_routes`.
    shell = AccountViews(
        fort=fort,
        auth=auth,
        notices=notices,
        base_context=base_context,
        page=page,
        redirect=redirect,
        verify_csrf=verify_csrf,
        translator_for=translator_for,
    )
    register_account_routes(router, shell)
    register_notification_routes(router, shell)

    # -- dashboard ----------------------------------------------------------

    @router.get("/", response_class=HTMLResponse, name="fastfort:dashboard")
    async def dashboard(request: Request) -> HTMLResponse:
        days, chosen = _dashboard_window(request, settings.admin)

        # One unit of work for the whole page, however many widgets it has:
        # eleven cards that each opened their own would be eleven connections
        # for one page load. Nothing here writes, so it commits nothing.
        async with fort.backend.unit_of_work() as uow:
            cards = await fort.dashboard.resolve(
                DashboardContext(
                    fort=fort,
                    uow=uow,
                    days=days,
                    list_url=list_url,
                    admin_for=admin_for,
                    chosen=chosen,
                )
            )

        context = base_context(request, None) | {
            # Translated like every other page's title: left as a literal, the
            # browser tab said "Dashboard" on an admin in any language.
            "page_title": translator_for(request)("Dashboard"),
            "cards": cards,
            "models": len(fort.registry),
            "dialect": fort.backend.dialect,
            "issues": fort.check(),
            "ranges": settings.admin.dashboard_ranges,
            "days": days,
            "range_chosen": chosen,
        }
        if settings.ui.chart_library:
            # The library first, then the call that hands it the numbers --
            # both deferred, so document order is execution order. Only on this
            # page: no other page has a chart to draw.
            context |= {
                "chart_script": settings.ui.chart_url,
                "extra_scripts": ("fastfort-charts.js",),
            }
        return page(request, "dashboard.html", context)

    # -- favorites ----------------------------------------------------------

    #: Declared before `/{model_key}/`, which would otherwise match "favorites"
    #: as a registry key and answer 404 for a page that exists.
    @router.get("/favorites", response_class=HTMLResponse, name="fastfort:favorites")
    async def favorites_view(request: Request) -> HTMLResponse:
        if fort.favorites is None:
            raise HTTPException(status_code=404, detail="Favorites are not enabled.")

        user = request.scope.get("fastfort_user")
        entries = await fort.favorites.list_for_user(user=user)

        translate = translator_for(request)
        # Grouped by model, because a flat list of forty rows drawn from six
        # tables reads as noise -- the model is what tells you what you are
        # looking at when the label alone is "1042".
        groups: dict[str, dict[str, Any]] = {}
        for entry in entries:
            group = groups.setdefault(
                entry.model_key,
                {
                    "model_key": entry.model_key,
                    "title": _title_of(
                        getattr(fort.registry.get_by_key(entry.model_key), "admin", None),
                        entry.model_key,
                    ),
                    "url": list_url(entry.model_key),
                    "icon": getattr(
                        getattr(fort.registry.get_by_key(entry.model_key), "admin", None),
                        "icon",
                        None,
                    ),
                    "rows": [],
                },
            )
            group["rows"].append(
                {
                    "label": entry.label,
                    "url": f"{admin_url}/{entry.model_key}/{quote(entry.object_key, safe='')}/",
                    "object_key": entry.object_key,
                    "favorite_url": f"{admin_url}/{entry.model_key}/favorite",
                }
            )

        context = base_context(request, None) | {
            "page_title": translate("Favourites"),
            "breadcrumbs": ({"label": translate("Favourites"), "url": None},),
            "groups": list(groups.values()),
            "total": len(entries),
        }
        return page(request, "favorites.html", context)

    @router.post("/{model_key}/favorite", name="fastfort:favorite")
    async def favorite_toggle(request: Request, model_key: str) -> Any:
        """Star or unstar one row, and return to where the press came from.

        A redirect rather than a rendered page: this is a POST that changes one
        bit, and answering it with HTML would leave a resubmittable form in the
        history of every list anybody stars from. `fastfort.js` intercepts it
        and swaps the button in place, so the redirect is the no-script path.
        """
        if fort.favorites is None:
            raise HTTPException(status_code=404, detail="Favorites are not enabled.")

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            # Handled rather than raised, the same way `add_submit` handles it:
            # a stale tab is the common cause, and a traceback is a worse
            # answer to it than a sentence and the page back.
            return redirect(list_url(model_key), notices.danger(exc.message))

        model_admin = _require_admin(admin_for, model_key)
        form = await request.form()
        raw = str(form.get("object_key") or "")
        entry = fort.registry.entry_for_key(model_key)

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            obj = await _require_object(adapter, parse_key(model_admin.spec, raw))
            # Read the label now: `toggle` opens work of its own, and past this
            # block the instance is detached.
            label = adapter.label_for(obj)

        # `next` comes from a hidden field in a form on some page of this
        # admin, which is exactly the shape `?next=//evil.com` exploits.
        back = safe_next_url(str(form.get("next") or ""), fallback=list_url(model_key))

        # `fastfort.js` asks for the answer rather than the page, the same way
        # a live list update does. Without this the script's fetch would follow
        # the 303 and pull a whole list page down to learn one bit.
        quiet = request.headers.get("x-fastfort-partial") == "favorite"

        user = request.scope.get("fastfort_user")
        try:
            starred = await fort.favorites.toggle(user=user, model_key=model_key, obj=obj)
        except ValidationError as exc:
            if quiet:
                return JSONResponse({"error": str(exc)}, status_code=409)
            return redirect(back, Message(MessageLevel.WARNING, str(exc)))

        translate = translator_for(request)
        note = (
            translate("{name} added to favourites", name=label)
            if starred
            else translate("{name} removed from favourites", name=label)
        )
        if quiet:
            return JSONResponse({"starred": starred, "message": note})
        return redirect(back, Message(MessageLevel.SUCCESS, note))

    # -- audit log ----------------------------------------------------------

    #: Beside `/favorites`, and for the same reason: a page about the whole
    #: admin rather than about one model.
    @router.get("/activity", response_class=HTMLResponse, name="fastfort:activity")
    async def activity_view(request: Request) -> HTMLResponse:
        """Everything the admin wrote, newest first, fifty to a page."""
        audit = fort.audit_log
        if audit is None:
            raise HTTPException(status_code=404, detail="The audit log is not enabled.")

        translate = translator_for(request)
        page_number = _positive_int(request.query_params.get("p"), default=1)
        # Only a registered key filters. Anything else is a stale link, and
        # answering it with every entry is better than an empty page that
        # looks like nothing ever happened.
        wanted = request.query_params.get("model", "")
        model_key = wanted if fort.registry.get_by_key(wanted) is not None else ""

        events, older = await audit.recent(model_key=model_key, page=page_number)

        def page_link(number: int) -> str:
            params = {"model": model_key} if model_key else {}
            return _with_params(f"{admin_url}/activity", params, {"p": str(number)})

        context = base_context(request, None) | {
            "page_title": translate("Activity"),
            "breadcrumbs": ({"label": translate("Activity"), "url": None},),
            "heading": translate("Activity"),
            "events": _audit_events(
                events,
                admin_for=admin_for,
                translate=translate,
                object_url=lambda key, raw: f"{admin_url}/{key}/{quote(raw, safe='')}/",
                named=True,
            ),
            "back_url": None,
            "newer_url": page_link(page_number - 1) if page_number > 1 else None,
            "older_url": page_link(page_number + 1) if older else None,
        }
        return page(request, "history.html", context)

    @router.get(
        "/{model_key}/{object_key}/history",
        response_class=HTMLResponse,
        name="fastfort:history",
    )
    async def history_view(request: Request, model_key: str, object_key: str) -> HTMLResponse:
        """One row's history.

        The row has to exist: a history page for a key that resolves to nothing
        would confirm, to anyone guessing keys, which ones used to. What a
        deleted row was is on the activity page, filtered to its model.
        """
        audit = fort.audit_log
        if audit is None:
            raise HTTPException(status_code=404, detail="The audit log is not enabled.")

        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        key = parse_key(model_admin.spec, object_key)
        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            instance = await _require_object(adapter, key)
            label = adapter.label_for(instance)
            key = adapter.primary_key_of(instance)

        stored = key_separator.join(str(part) for part in key)
        events = await audit.history(model_key=model_key, object_key=stored)

        translate = translator_for(request)
        title = _title_of(model_admin, model_key)
        context = base_context(request, model_key) | {
            "page_title": translate("History of {name}", name=label),
            "breadcrumbs": (
                {"label": title, "url": list_url(model_key)},
                {"label": label, "url": object_url(model_key, key)},
                {"label": translate("History"), "url": None},
            ),
            "heading": translate("History of {name}", name=label),
            "events": _audit_events(
                events,
                admin_for=admin_for,
                translate=translate,
                object_url=None,
                named=False,
            ),
            "back_url": object_url(model_key, key),
            "newer_url": None,
            "older_url": None,
        }
        return page(request, "history.html", context)

    # -- list ---------------------------------------------------------------

    @router.get("/{model_key}/", response_class=HTMLResponse, name="fastfort:list")
    async def list_view(request: Request, model_key: str) -> HTMLResponse:
        try:
            model_admin = admin_for(model_key)
        except RegistrationError as exc:
            # An unknown key is a 404, not a 500: it is usually a stale bookmark.
            raise HTTPException(
                status_code=404, detail=f"No admin is registered for {model_key!r}."
            ) from exc

        entry = fort.registry.entry_for_key(model_key)
        spec = model_admin.spec
        params = _flat_params(request)

        query = ListQuery.from_params(
            params,
            sortable_fields=spec.sortable_fields,
            filterable_fields=model_admin.filter_field_names(),
            spatial_fields=spec.spatial_fields,
            vector_fields=spec.vector_fields,
            searchable=bool(model_admin.searchable()),
            default_ordering=model_admin.default_ordering(),
            page_size=model_admin.page_size(settings.admin.page_size),
            max_page_size=settings.admin.max_page_size,
        )

        # `?trashed=1` asks for the trash view instead of the ordinary list.
        # Not a filter a project can declare through `list_filter` -- nobody
        # should be able to reach it by guessing a query-string key -- so it
        # is merged in after `from_params` has already validated everything
        # the request is allowed to ask for on its own.
        trashed = params.get("trashed") == "1" and model_admin.soft_delete_field is not None
        if model_admin.soft_delete_field is not None:
            query = replace(
                query, filters=(*query.filters, model_admin.soft_delete_filter(trashed=trashed))
            )

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(
                entry.model,
                uow,
                key=model_key,
                search_fields=model_admin.searchable(),
                select_related=tuple(model_admin.select_related),
                prefetch_related=tuple(model_admin.prefetch_related),
            )
            try:
                page_result = await adapter.list(query)
            except ValidationError:
                # A malformed filter value in the URL should not 500; showing the
                # unfiltered list with the input cleared is the useful recovery.
                query = ListQuery(
                    search=query.search,
                    ordering=query.ordering,
                    page=1,
                    page_size=query.page_size,
                )
                page_result = await adapter.list(query)

            filter_controls = await _filter_controls(
                spec,
                model_admin,
                params,
                adapter,
                settings.admin.autocomplete_limit,
                translator_for(request),
                autocomplete_url=f"{admin_url}/{model_key}/autocomplete",
                target_search_fields={
                    name: _target_search_fields(admin_for, spec.field(name))
                    for name in model_admin.list_filter
                    if spec.get(name) is not None and spec.field(name).is_relation
                },
            )

            drilldown = None
            if model_admin.date_hierarchy is not None:
                drilldown = await hierarchy.build(
                    adapter,
                    query,
                    model_admin.date_hierarchy,
                    params,
                    url=lambda changes: _with_params(list_url(model_key), params, changes),
                    translate=translator_for(request),
                )

        columns = tuple(model_admin.columns())
        context_translator = translator_for(request)

        # One query for the whole page, outside the unit of work above because
        # the favorites table is not this model's. `frozenset()` when the
        # feature is off, which is what makes the template's star disappear
        # without a second condition anywhere.
        starred = await _starred_keys(fort, request, model_key)

        def page_url(number: int) -> str:
            return _with_params(list_url(model_key), params, {"p": str(number)})

        # A live update asks for the results only. Both paths render the same
        # fragment from the same context, so they cannot drift apart.
        partial = request.headers.get("x-fastfort-partial") == "results"
        model_title = model_admin.title
        model_singular = model_admin.singular

        # The trash view offers Restore in place of Delete -- `action_specs()`
        # returns both once `soft_delete_field` is set, because it has no
        # notion of which list a request is looking at; that is decided here,
        # the one place that already knows.
        actions = model_admin.action_specs()
        if model_admin.soft_delete_field is not None:
            wanted = RESTORE_ACTION if trashed else DELETE_ACTION
            actions = tuple(
                a
                for a in actions
                if a.name == wanted or a.name not in (DELETE_ACTION, RESTORE_ACTION)
            )

        context = base_context(request, model_key) | {
            "page_title": model_title,
            "breadcrumbs": ({"label": model_title, "url": None},),
            # Resolved here rather than translated in the template: the name may
            # come from a per-language mapping the admin declared, in which case
            # there is nothing for the catalogue to look up.
            "model_title": model_title,
            "model_singular": model_singular,
            "admin": model_admin,
            "trashed": trashed,
            "trash_url": (
                _with_params(list_url(model_key), params, {"trashed": "1", "p": None})
                if model_admin.soft_delete_field is not None and not trashed
                else None
            ),
            "list_url_no_trash": (
                _with_params(list_url(model_key), params, {"trashed": None, "p": None})
                if trashed
                else None
            ),
            "page": page_result,
            "query": query,
            "list_url": list_url(model_key),
            "add_url": f"{admin_url}/{model_key}/add",
            "columns": _column_headers(
                spec, columns, query, params, list_url(model_key), context_translator, model_admin
            ),
            "rows": _rows(
                model_admin,
                spec,
                page_result.items,
                columns,
                f"{admin_url}/{model_key}",
                media_url=f"{admin_url}/media",
                starred=starred,
            ),
            # `None` when the feature is off, which is the only thing the
            # template checks before drawing a star at all.
            "favorite_url": (
                f"{admin_url}/{model_key}/favorite" if fort.favorites is not None else None
            ),
            "filters": filter_controls,
            "drilldown": drilldown,
            "drill_params": _drill_params(model_admin.date_hierarchy, params, filter_controls),
            # Named in the delete confirmation, so it says what else goes. Not
            # asked for a soft-delete model: the row does not leave the
            # table, so nothing pointing at it needs to cascade, and naming
            # relations that will not actually be touched is the trap this
            # hint exists to prevent, not cause.
            "cascades": () if model_admin.soft_delete_field is not None else _cascades(model_admin),
            "active_filters": _active_filters(
                filter_controls, query, params, list_url(model_key), context_translator
            ),
            "actions": actions,
            # Only when something is editable in place: the template wraps the
            # table in a form on the strength of this, and an empty form
            # around a read-only table is markup nobody needs.
            # The in-place controls need the same widget -> input-type table
            # the form uses, so a date cell gets `type="date"` here too.
            "input_types": INPUT_TYPES,
            "list_edit_url": (
                f"{admin_url}/{model_key}/list-edit" if model_admin.list_editable else None
            ),
            "action_url": f"{admin_url}/{model_key}/action",
            # The export keeps the current search, filters and ordering, so the
            # file is the table on screen rather than the whole model.
            "exports": (
                [
                    {
                        "label": fmt.label,
                        "url": _with_params(
                            f"{admin_url}/{model_key}/export", params, {"format": name, "p": None}
                        ),
                    }
                    for name, fmt in EXPORT_FORMATS.items()
                ]
                if model_admin.exportable
                else []
            ),
            # No query string on it, unlike the export: an import is not a view
            # of anything, so carrying the list's filters onto it would suggest
            # the upload is somehow scoped by them.
            "import_url": (f"{admin_url}/{model_key}/import" if model_admin.importable else None),
            "ordering_param": ",".join(sort.as_token() for sort in query.ordering),
            "page_url": page_url,
            "page_links": _page_links(page_result, page_url),
            "page_sizes": [
                {
                    "size": size,
                    # Changing the size resets to page one: page 7 of 20-row
                    # pages is not page 7 of 100-row pages.
                    "url": _with_params(list_url(model_key), params, {"ps": str(size), "p": None}),
                    "current": size == query.page_size,
                }
                for size in _page_size_choices(settings.admin, query.page_size)
            ],
        }
        return page(request, "model/_results.html" if partial else "model/list.html", context)

    # -- export -------------------------------------------------------------

    @router.get("/{model_key}/export", name="fastfort:export")
    async def export_view(request: Request, model_key: str) -> Any:
        """The current view as a file.

        The whole result set, not the page on screen: someone exporting a
        filtered list wants the filter's answer, and paging through it by hand
        to reassemble the file is the thing the button exists to avoid. The same
        `ListQuery` the list view builds is reused so the file cannot disagree
        with the table it came from.

        Capped by `AdminSettings.export_limit`, because an export runs with no
        pagination and a mis-clicked export of ten million rows is a request that
        never finishes.
        """
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        spec = model_admin.spec

        chosen = request.query_params.get("format", "csv")
        if chosen not in EXPORT_FORMATS or not model_admin.exportable:
            raise HTTPException(status_code=404, detail="No such export format.")
        export_format = EXPORT_FORMATS[chosen]

        params = _flat_params(request)
        query = ListQuery.from_params(
            params,
            sortable_fields=spec.sortable_fields,
            filterable_fields=model_admin.filter_field_names(),
            spatial_fields=spec.spatial_fields,
            vector_fields=spec.vector_fields,
            searchable=bool(model_admin.searchable()),
            default_ordering=model_admin.default_ordering(),
            page_size=settings.admin.export_chunk_size,
            max_page_size=settings.admin.export_chunk_size,
        )

        columns = tuple(model_admin.export_columns())
        translate = translator_for(request)
        headers = [
            translate(model_admin.field_label(name, _column_label(spec, name))) for name in columns
        ]

        rows = await _export_rows(
            fort, entry, model_admin, query, columns, settings.admin.export_limit
        )
        writer = {"csv": stream_csv, "json": stream_json}.get(chosen, stream_xlsx)
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%d")
        filename = f"{model_key}-{stamp}.{export_format.extension}"

        return StreamingResponse(
            writer(headers, rows),
            media_type=export_format.media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # -- import ---------------------------------------------------------------

    def _require_importable(model_key: str) -> ModelAdmin:
        model_admin = _require_admin(admin_for, model_key)
        if not model_admin.importable:
            # 404 rather than 403, for the same reason a missing row is: a model
            # that does not accept uploads should not confirm that it exists
            # here any more than it would anywhere else.
            raise HTTPException(status_code=404, detail="This model does not accept imports.")
        return model_admin

    def import_context(
        request: Request, model_key: str, model_admin: ModelAdmin, translate: Translator
    ) -> dict[str, Any]:
        return base_context(request, model_key) | {
            "page_title": translate("Import {name}", name=model_admin.title.lower()),
            "model_title": model_admin.title,
            "heading": translate("Import {name}", name=model_admin.title.lower()),
            "breadcrumbs": (
                {"label": model_admin.title, "url": list_url(model_key)},
                {"label": translate("Import"), "url": None},
            ),
            "list_url": list_url(model_key),
            "action_url": f"{admin_url}/{model_key}/import",
            "template_url": f"{admin_url}/{model_key}/import/template",
            "formats": list(EXPORT_FORMATS.values()),
            "columns": _import_columns(model_admin),
            "plan": None,
            "error": None,
            "error_tone": "danger",
            "filename": "",
            "checked_only": False,
        }

    @router.get("/{model_key}/import/template", name="fastfort:import-template")
    async def import_template(request: Request, model_key: str) -> Any:
        """A file with the right columns, and a row saying what each one wants.

        The hint row is the point. A duration, a range and a point have no
        spelling anybody guesses right the first time, and being told in the file
        beats being told by an error report afterwards. Every hint cell fails to
        parse, so a template uploaded unchanged reports itself as one bad row
        rather than importing a row of instructions.
        """
        model_admin = _require_importable(model_key)
        chosen = request.query_params.get("format", "csv")
        if chosen not in EXPORT_FORMATS:
            raise HTTPException(status_code=404, detail="No such template format.")
        template = EXPORT_FORMATS[chosen]

        translate = translator_for(request)
        headers, rows = template_rows(model_admin.spec, model_admin, translate)
        writer = {"csv": stream_csv, "json": stream_json}.get(chosen, stream_xlsx)
        filename = f"{model_key}-template.{template.extension}"

        return StreamingResponse(
            writer(headers, rows),
            media_type=template.media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/{model_key}/import", response_class=HTMLResponse, name="fastfort:import")
    async def import_form(request: Request, model_key: str) -> Any:
        model_admin = _require_importable(model_key)
        return page(
            request,
            "model/import.html",
            import_context(request, model_key, model_admin, translator_for(request)),
        )

    @router.post("/{model_key}/import", name="fastfort:import-submit")
    async def import_submit(request: Request, model_key: str) -> Any:
        """Check a whole file, then write all of it or none of it.

        All-or-nothing on purpose. A half-applied spreadsheet is worse than a
        rejected one: the rejection is a list of line numbers somebody can act
        on, and the half-application is a data set nobody can tell apart from
        the one they meant to upload. One unit of work covers every row, so a
        failure on line nine hundred takes the first eight hundred and
        ninety-nine back out with it.
        """
        model_admin = _require_importable(model_key)
        entry = fort.registry.entry_for_key(model_key)
        translate = translator_for(request)
        submitted = await _form_data(request, settings.media)

        upload = submitted.get("file")
        context = import_context(request, model_key, model_admin, translate)

        if not isinstance(upload, UploadedFile) or not upload.chosen:
            context["error"] = translate("Choose a file to import.")
            return page(request, "model/import.html", context)

        try:
            kind = sniff_format(upload.filename, upload.content)
            headers, rows = read_table(upload.content, kind)
            plan = build_plan(headers, rows, model_admin.spec, model_admin)
        except ImportFileError as exc:
            context |= {"error": str(exc), "error_tone": exc.tone}
            return page(request, "model/import.html", context)

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            await _resolve_relations(
                adapter,
                model_admin,
                plan,
                lambda field: _target_search_fields(admin_for, field),
            )

            checking = str(submitted.get("check", "")) in ("1", "true", "on")
            written = 0
            imported: list[tuple[Hook, str, Any]] = []

            async def announce(hook: Hook, obj: Any) -> None:
                """The before half now, the after half once the import commits.

                An import either applies whole or rolls back whole, and it can
                still fail on a row several hundred lines in -- so an
                `AFTER_CREATE` emitted here would announce rows that are about
                to go back out again.
                """
                if hook in (Hook.BEFORE_CREATE, Hook.BEFORE_UPDATE):
                    await emit_write(request, hook, model_key, obj)
                else:
                    imported.append((hook, model_key, obj))

            if not plan.errors and not checking:
                written = await _apply_import(adapter, model_admin, plan, announce)

            if plan.errors or checking:
                # Rolled back explicitly rather than left to the context
                # manager. On the checking path there is nothing to keep; on the
                # error path there may be several hundred rows that were written
                # before the failure, and taking them back out is the
                # all-or-nothing this feature promises. Everything the page
                # renders below was read before this point.
                await uow.rollback()
                context |= {
                    "plan": plan,
                    "filename": upload.filename,
                    "checked_only": checking and not plan.errors,
                }
                return page(request, "model/import.html", context)

        # Only here, past every rollback above: an import announces what it
        # wrote once the whole file is durable.
        await emit_writes(request, imported)

        return redirect(
            list_url(model_key),
            Message(
                MessageLevel.SUCCESS,
                translate(
                    "Imported {count} rows from {name}.", count=written, name=upload.filename
                ),
            ),
        )

    # -- autocomplete -------------------------------------------------------

    @router.get("/{model_key}/autocomplete", name="fastfort:autocomplete")
    async def autocomplete(request: Request, model_key: str) -> Any:
        """Options for one relation field, searched by term.

        This is what makes a foreign key onto a large table usable. The
        alternative -- rendering every row as an `<option>` -- is several
        megabytes of HTML on a table of fifty thousand customers, which is the
        point at which a stock admin stops being usable at all.

        Behind the same gate as every other view: the labels it returns are rows
        of the target table, so an open endpoint here would leak the contents of
        a model to anyone who knew the URL.
        """
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)

        field_name = request.query_params.get("field", "")
        field_spec = model_admin.spec.get(field_name)
        if field_spec is None or not field_spec.is_relation:
            raise HTTPException(status_code=404, detail="No such relation field.")

        term = request.query_params.get("q", "")[:100]
        limit = settings.admin.autocomplete_limit

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            # One past the limit, so the answer can say whether it is complete
            # rather than silently cutting the list off at a round number.
            found = await adapter.related_choices(
                field_name,
                term,
                limit=limit + 1,
                search_fields=_target_search_fields(admin_for, field_spec),
            )

        return {
            "results": [
                {"value": choice.value, "label": choice.label or str(choice.value)}
                for choice in found[:limit]
            ],
            "more": len(found) > limit,
        }

    # -- create, change, delete ---------------------------------------------

    def object_url(model_key: str, key: tuple[Any, ...]) -> str:
        joined = key_separator.join(str(part) for part in key)
        return f"{admin_url}/{model_key}/{quote(joined, safe='')}/"

    def parse_key(spec: ModelSpec, raw: str) -> tuple[Any, ...]:
        parts = raw.split(key_separator) if len(spec.primary_key) > 1 else [raw]
        if len(parts) != len(spec.primary_key):
            raise HTTPException(status_code=404, detail="Malformed object key.")
        return tuple(parts)

    def form_relations(model_admin: ModelAdmin) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Relations a form has to have loaded before it can render.

        Reading `product.category` on a lazily loaded attribute raises
        MissingGreenlet under asyncio, so the eager loads cannot be left to the
        admin's `select_related` -- a project that did not declare it would get a
        500 on the edit page rather than a slow one.
        """
        to_one = tuple(
            field.name
            for field in model_admin.spec
            if field.is_relation and not field.type.is_multi_valued
        )
        to_many = tuple(
            field.name for field in model_admin.spec if field.type is FieldType.MANY_TO_MANY
        )
        return (
            tuple(dict.fromkeys((*model_admin.select_related, *to_one))),
            tuple(dict.fromkeys((*model_admin.prefetch_related, *to_many))),
        )

    #: Resolved inline configurations, per model key. Built on first use rather
    #: than at registration: an inline needs the child's spec, and introspection
    #: is the backend's job and costs a round trip the first time.
    inline_cache: dict[str, tuple[InlineAdmin, ...]] = {}

    def inlines_for(model_key: str, model_admin: ModelAdmin) -> tuple[InlineAdmin, ...]:
        """This admin's inlines, each bound to its child's spec.

        A child model does not have to be registered -- an order line is often
        only ever edited on its order -- so its key falls back to the derived
        one, exactly as `FastFort`'s own relation resolver does.
        """
        if model_key not in inline_cache:
            resolved: list[InlineAdmin] = []
            for declared in model_admin.inlines:
                entry = fort.registry.get(declared.model)
                child_key = entry.key if entry is not None else default_model_key(declared.model)
                child_spec = fort.backend.introspect(declared.model, key=child_key)
                resolved.append(declared(child_spec, model_admin.spec))
            inline_cache[model_key] = tuple(resolved)
        return inline_cache[model_key]

    async def inline_sets(
        model_key: str, model_admin: ModelAdmin, uow: Any, parent_pk: tuple[Any, ...] | None
    ) -> list[InlineSet]:
        """Every inline on this form, with its children loaded."""
        built: list[InlineSet] = []
        for inline in inlines_for(model_key, model_admin):
            child_adapter = fort.backend.adapter(inline.model, uow, key=inline.spec.key)
            built.append(
                await build_inline_set(
                    inline,
                    adapter=child_adapter,
                    parent_pk=parent_pk,
                    choice_limit=settings.admin.autocomplete_limit,
                )
            )
        return built

    def token_context(
        request: Request, model_key: str, *, secret: str = "", issued: Any = None
    ) -> dict[str, Any]:
        """The minting page, and the one page that ever holds a live secret.

        `secret` is empty on the way in and filled on the way out. It reaches
        the template and nowhere else -- not the session, not a flash message,
        not the redirect that would put it in a URL and therefore in a proxy
        log.
        """
        model_admin = _require_admin(admin_for, model_key)
        translate = translator_for(request)
        return base_context(request, model_key) | {
            "page_title": translate("New token"),
            "model_title": model_admin.title,
            "breadcrumbs": (
                {"label": model_admin.title, "url": list_url(model_key)},
                {"label": "New token", "url": None},
            ),
            "admin": model_admin,
            "secret": secret,
            "issued": issued,
            # Always present. The renderer is strict, so a key the template
            # reads on its ordinary path cannot be one the error path adds.
            "error": "",
            "action_url": f"{admin_url}/{model_key}/add",
            "cancel_url": list_url(model_key),
        }

    async def mint_token(request: Request, model_key: str) -> Any:
        """Issue a token and show its secret, once.

        Renders rather than redirects, and that is the whole shape of it: a
        redirect would have to carry the secret in the URL or in a flash
        message, and both are places it would be written down -- a proxy log
        for the first, a signed cookie for the second. Rendering it into this
        one response means the secret exists in exactly one place that can be
        read, and refreshing the page produces the minting form again rather
        than the secret.
        """
        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(list_url(model_key), notices.danger(exc.message))

        submitted = await request.form()
        name = str(submitted.get("name", "")).strip()
        scopes = str(submitted.get("scopes", "")).strip()
        raw_expiry = str(submitted.get("expires_at", "")).strip()

        expires_at: dt.datetime | None = None
        if raw_expiry:
            try:
                expires_at = dt.datetime.fromisoformat(raw_expiry)
            except ValueError:
                context = token_context(request, model_key)
                context["error"] = "That expiry is not a date FastFort can read."
                return page(request, "model/new_token.html", context)
            if expires_at.tzinfo is None:
                # A `datetime-local` control has no zone, and comparing a naive
                # value against an aware `now` raises rather than answering.
                expires_at = expires_at.replace(tzinfo=dt.UTC)

        actor = await fort.auth.current_user(request)
        if actor is None:
            return redirect(list_url(model_key), notices.danger("Sign in again to mint a token."))

        issued = await fort.api_tokens.issue(
            user=actor, name=name, scopes=scopes, expires_at=expires_at
        )
        return page(
            request,
            "model/new_token.html",
            token_context(request, model_key, secret=issued.secret, issued=issued.obj),
        )

    def is_token_model(model_key: str) -> bool:
        """Whether this registration is the table `enable_api_tokens` was given.

        A token is minted rather than typed -- the secret has to be generated,
        and shown exactly once -- so the add view for this one model answers
        with a different page. Checked by identity against the model the
        service holds, so a second table with the same columns is not mistaken
        for it.
        """
        tokens = fort.api_tokens
        if tokens is None:
            return False
        entry = fort.registry.entry_for_key(model_key)
        return bool(entry.model is tokens.model)

    async def emit_write(
        request: Request,
        hook: Hook,
        model_key: str,
        obj: Any,
        changes: Mapping[str, Any] | None = None,
    ) -> None:
        """One CRUD event, with the kwargs `Hook` documents for it.

        `changes` travels only with the update pair, because that is what the
        contract in `core/hooks.py` states and a listener written against it
        takes by name.

        Where these fire is the load-bearing half. `BEFORE_*` runs inside the
        transaction, immediately before the write, so a listener that raises
        aborts it -- which is what makes a veto possible at all. `AFTER_*`
        runs once the transaction has committed, so "after_create" means the
        row is durable rather than merely flushed: a listener that sends an
        email or pushes to a queue must not fire for a change that then rolled
        back. It is the same rule `form.commit_files` already follows for a
        staged upload, for the same reason.

        The cost of that split is that a listener raising on `AFTER_*` cannot
        undo the write -- it surfaces as an error on a request that did change
        the database. Deliberate: `core/hooks.py` states that listener errors
        propagate, and swallowing them here would mean a project believes work
        happened when it did not.
        """
        extra = {"changes": dict(changes)} if changes is not None else {}
        await fort.hooks.emit(hook, request=request, model_key=model_key, obj=obj, **extra)

    async def emit_writes(request: Request, events: Sequence[tuple[Hook, str, Any]]) -> None:
        """The `AFTER_*` half of a batch, once its transaction is durable.

        Bulk paths write many rows in one transaction, so what they did has to
        be carried out of the `async with` block and emitted after it -- one
        event per row, in the order they were written.
        """
        for hook, model_key, obj in events:
            await emit_write(request, hook, model_key, obj)

    async def bind_all_inlines(
        model_key: str, model_admin: ModelAdmin, uow: Any, submitted: Any
    ) -> tuple[list[InlineSet], list[Any], bool]:
        """Read every inline out of a submission, writing nothing.

        The sets come back rebuilt from what was posted, which is what lets a
        form that failed validation -- on the parent or on a child -- render
        again with every typed value still in place.
        """
        bound: list[InlineSet] = []
        plans: list[Any] = []
        ok = True

        for skeleton in await inline_sets(model_key, model_admin, uow, None):
            rebuilt, plan = bind_inline_set(skeleton, submitted)
            bound.append(rebuilt)
            plans.append(plan)
            if rebuilt.has_errors:
                ok = False
        return bound, plans, ok

    async def relation_choices(
        adapter: Any, model_admin: ModelAdmin
    ) -> tuple[dict[str, tuple[Choice, ...]], frozenset[str]]:
        """Options for every relation field on the form, and which ones overflowed.

        Bounded by `autocomplete_limit`: a dropdown over a million rows is not a
        usable control, and building it would stall the page. One row past the
        limit is fetched deliberately -- it is the difference between "this is
        the whole list" and "there is more", and the second case is what turns
        the control into a searching one instead of a truncated one.
        """
        options: dict[str, tuple[Choice, ...]] = {}
        remote: set[str] = set()
        limit = settings.admin.autocomplete_limit

        for field_spec in model_admin.spec:
            if not field_spec.is_relation or field_spec.type is FieldType.REVERSE_FK:
                continue
            found = await adapter.related_choices(field_spec.name, "", limit=limit + 1)
            if len(found) > limit:
                remote.add(field_spec.name)
                continue
            options[field_spec.name] = tuple(
                Choice(value=choice.value, label=choice.label or str(choice.value))
                for choice in found
            )
        return options, frozenset(remote)

    def form_context(
        request: Request,
        model_key: str,
        model_admin: ModelAdmin,
        form: Form,
        *,
        instance: Any = None,
        label: str = "",
        pk: tuple[Any, ...] | None = None,
        inlines: list[InlineSet] | None = None,
        starred: bool = False,
    ) -> dict[str, Any]:
        # A popup is the same form without the shell: it is opened from a field
        # on another form, so a sidebar full of other models is noise, and there
        # is nowhere for it to navigate to.
        popup = request.query_params.get(POPUP_PARAM) == "1"
        # The form has to post back to a URL that still says it is a popup.
        # Without this the save looked like any other, redirected to the change
        # page, and the window sat there open showing "… was created" while the
        # form that opened it waited for a value that never arrived.
        popup_query = ""
        if popup:
            popup_query = "?" + urlencode(
                {POPUP_PARAM: "1", "_field": request.query_params.get("_field", "")}
            )
        editing = instance is not None
        # Read off the instance only when the caller did not already have it. A
        # rollback expires every attribute in the session, so a view rendering
        # this page on an error path passes the key it read while the row was
        # still live -- reading it here instead is a synchronous refresh against
        # an async session, which crashes rather than returning a stale value.
        if pk is None:
            key = model_admin.spec.primary_key
            pk = tuple(getattr(instance, name) for name in key) if editing else ()

        # Built through the translator with a placeholder, not with an f-string.
        # An f-string produces a sentence the catalogue can never match, which is
        # how "Save changes" stayed English on an otherwise translated page while
        # the catalogue sat there carrying a translation for it.
        translate = translator_for(request)
        model_title = model_admin.title
        model_singular = model_admin.singular
        singular = model_singular.lower()
        heading = label if editing else translate("Add {name}", name=singular)

        return base_context(request, model_key) | {
            "page_title": heading,
            "model_title": model_title,
            "model_singular": model_singular,
            "breadcrumbs": (
                {"label": model_title, "url": list_url(model_key)},
                {"label": label if editing else "Add", "url": None},
            ),
            "admin": model_admin,
            "form": form,
            "heading": heading,
            "subheading": model_admin.spec.key if editing else None,
            "list_url": list_url(model_key),
            "action_url": (
                f"{object_url(model_key, pk)}{popup_query}"
                if editing
                else f"{admin_url}/{model_key}/add{popup_query}"
            ),
            "autocomplete_url": f"{admin_url}/{model_key}/autocomplete",
            "media_url": f"{admin_url}/media",
            # Where each relation points, so the control can offer the same
            # add/change/view buttons Django puts beside a foreign key. Absent
            # for a target with no admin of its own, which is normal: a model can
            # be pointed at without having a page.
            "relation_links": _relation_links(admin_for, model_admin, admin_url),
            "popup": popup,
            "cascades": () if model_admin.soft_delete_field is not None else _cascades(model_admin),
            "delete_url": f"{object_url(model_key, pk)}delete" if editing else None,
            # Nothing to star until the row exists, and nothing to star *from*
            # inside a popup: that window belongs to the field that opened it
            # and closes as soon as it has answered.
            "favorite_url": (
                f"{admin_url}/{model_key}/favorite"
                if editing and not popup and fort.favorites is not None
                else None
            ),
            "starred": starred,
            "history_url": (
                f"{object_url(model_key, pk)}history"
                if editing and not popup and fort.audit_log is not None
                else None
            ),
            # Unquoted -- this goes into a form field rather than a URL, and
            # quoting it here would have the endpoint look up a key escaped
            # twice. Same reasoning as `row.key` in `_rows`.
            "object_key": "~".join(str(part) for part in pk),
            "object_label": label if editing else "",
            "submit_label": (
                translate("Save changes") if editing else translate("Create {name}", name=singular)
            ),
            "version_token": None,
            "input_types": INPUT_TYPES,
            "inlines": inlines or [],
            "extra_scripts": _extra_scripts(form),
        }

    @router.get("/{model_key}/add", response_class=HTMLResponse, name="fastfort:add")
    async def add_form(request: Request, model_key: str) -> Any:
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)

        if is_token_model(model_key):
            return page(request, "model/new_token.html", token_context(request, model_key))

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            choices, remote = await relation_choices(adapter, model_admin)
            form = Form(
                model_admin.spec,
                model_admin,
                relation_choices=choices,
                remote_relations=remote,
                media=settings.media,
            )
            # No parent yet, so no children to find: this is `extra` blank rows
            # and nothing else.
            sets = await inline_sets(model_key, model_admin, uow, None)
        return page(
            request,
            "model/form.html",
            form_context(request, model_key, model_admin, form, inlines=sets),
        )

    @router.post("/{model_key}/add", name="fastfort:add-submit")
    async def add_submit(request: Request, model_key: str) -> Any:
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)

        if is_token_model(model_key):
            return await mint_token(request, model_key)
        submitted = await _form_data(request, settings.media)

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(f"{admin_url}/{model_key}/add", notices.danger(exc.message))

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            choices, remote = await relation_choices(adapter, model_admin)
            form = Form(
                model_admin.spec,
                model_admin,
                relation_choices=choices,
                remote_relations=remote,
                auth_settings=settings.auth,
                media=settings.media,
                translate=translator_for(request),
            )
            cleaned = form.bind(submitted)
            # Bound before anything is written, for the same reason as in
            # `change_submit`: the error paths below cannot afford a query.
            # Rebuilt from what was posted rather than reloaded blank, so a
            # parent that fails validation does not discard the child rows
            # typed beside it.
            inline_bound, inline_plans, inlines_ok = await bind_all_inlines(
                model_key, model_admin, uow, submitted
            )

            if not form.is_valid or not inlines_ok:
                await uow.rollback()
                return page(
                    request,
                    "model/form.html",
                    form_context(request, model_key, model_admin, form, inlines=inline_bound),
                )

            try:
                # Before the write and inside the transaction, so a listener
                # that raises aborts the create rather than reporting one that
                # already happened. `obj` is the cleaned data here -- there is
                # no instance yet, which is the whole point of a before-create.
                await emit_write(request, Hook.BEFORE_CREATE, model_key, cleaned)
                created = await adapter.create(cleaned)
                # `create` flushes, so the parent has its key and the children
                # can point at it inside this same transaction.
                for plan in inline_plans:
                    await apply_inline_set(
                        plan,
                        adapter=fort.backend.adapter(
                            plan.inline.model, uow, key=plan.inline.spec.key
                        ),
                        parent=created,
                        spec=plan.inline.spec,
                    )
                label = adapter.label_for(created)
                key = adapter.primary_key_of(created)
                # Explicit rather than left to the context manager: a constraint
                # the database checks at commit has to be catchable here, or it
                # surfaces as a 500 on a save that looked like any other.
                await uow.commit()
            except (ValidationError, AdapterError) as exc:
                await uow.rollback()
                form.non_field_errors.append(exc.message)
                return page(
                    request,
                    "model/form.html",
                    form_context(request, model_key, model_admin, form),
                )

            # After the row is durable, not merely flushed: a file staged during
            # `bind()` must not be left on disk by a transaction that then rolls
            # back, which is a stored path pointing at nothing.
            form.commit_files()

        # Outside the block, for the same reason and one more: a listener that
        # raises here must not leave the context manager rolling back a
        # transaction that has already committed.
        await emit_write(request, Hook.AFTER_CREATE, model_key, created)

        if request.query_params.get(POPUP_PARAM) == "1":
            return _popup_result(request, renderer, base_context, model_key, key, label)

        translate = translator_for(request)
        return redirect(
            _after_save(
                submitted.get(SAVE_PARAM),
                record=object_url(model_key, key),
                add=f"{admin_url}/{model_key}/add",
                listing=list_url(model_key),
            ),
            notices.success(
                translate(
                    "{model} “{name}” was created.",
                    model=translate(model_admin.singular),
                    name=label,
                )
            ),
        )

    # `/add/` and friends would otherwise fall through to the change route below,
    # be read as the row whose key is "add", and answer 404. That is the URL a
    # Django hand types first and the one a browser offers from history, so a
    # working page looked missing. Registered before the change route because
    # FastAPI matches in order; 307 keeps the method and the query string.
    async def model_page_slash(request: Request, model_key: str) -> RedirectResponse:
        target = request.url.path.rstrip("/")
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(target, status_code=307)

    for slashless in ("add", "export", "import"):
        router.add_api_route(
            f"/{{model_key}}/{slashless}/",
            model_page_slash,
            methods=["GET"],
            include_in_schema=False,
        )

    @router.get("/{model_key}/{object_key}/", response_class=HTMLResponse, name="fastfort:change")
    async def change_form(request: Request, model_key: str, object_key: str) -> Any:
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)

        eager, prefetch = form_relations(model_admin)
        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(
                entry.model,
                uow,
                key=model_key,
                select_related=eager,
                prefetch_related=prefetch,
            )
            instance = await _require_object(adapter, parse_key(model_admin.spec, object_key))
            choices, remote = await relation_choices(adapter, model_admin)
            form = Form(
                model_admin.spec,
                model_admin,
                instance=instance,
                relation_choices=choices,
                remote_relations=remote,
                auth_settings=settings.auth,
                media=settings.media,
                translate=translator_for(request),
                locked=guard.locked_fields(
                    model_key, instance, actor=await fort.auth.current_user(request)
                ),
            )
            label = adapter.label_for(instance)
            sets = await inline_sets(model_key, model_admin, uow, adapter.primary_key_of(instance))
            row_key = "~".join(str(part) for part in adapter.primary_key_of(instance))

        # One membership test against the set the list view already knows how
        # to fetch, rather than a second query shaped only for this page.
        starred = row_key in await _starred_keys(fort, request, model_key)

        return page(
            request,
            "model/form.html",
            form_context(
                request,
                model_key,
                model_admin,
                form,
                instance=instance,
                label=label,
                inlines=sets,
                starred=starred,
            ),
        )

    @router.post("/{model_key}/{object_key}/", name="fastfort:change-submit")
    async def change_submit(request: Request, model_key: str, object_key: str) -> Any:
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        submitted = await _form_data(request, settings.media)

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(f"{admin_url}/{model_key}/", notices.danger(exc.message))

        eager, prefetch = form_relations(model_admin)
        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(
                entry.model,
                uow,
                key=model_key,
                select_related=eager,
                prefetch_related=prefetch,
            )
            instance = await _require_object(adapter, parse_key(model_admin.spec, object_key))
            choices, remote = await relation_choices(adapter, model_admin)
            form = Form(
                model_admin.spec,
                model_admin,
                instance=instance,
                relation_choices=choices,
                remote_relations=remote,
                auth_settings=settings.auth,
                media=settings.media,
                translate=translator_for(request),
                # The same names the form rendered read-only. Without it here a
                # protected password could still be set by posting the field,
                # which is the half of a read-only control that matters.
                locked=guard.locked_fields(
                    model_key, instance, actor=await fort.auth.current_user(request)
                ),
            )
            cleaned = form.bind(submitted)
            # Read while the row is live. A rollback expires every attribute on
            # every object in the session, `instance` included, and reading one
            # afterwards is a synchronous refresh against an async session
            # outside the greenlet bridge that makes those work -- a crash on
            # every edit that failed, which is the path that most needs to work.
            label = adapter.label_for(instance)
            key = adapter.primary_key_of(instance)

            # Bound once, here, rather than at each place that needs them.
            # Binding reads the relation options, which is a query -- and the
            # error paths below run after a failed write, where the session is
            # in no state to answer one.
            inline_bound, inline_plans, inlines_ok = await bind_all_inlines(
                model_key, model_admin, uow, submitted
            )

            def invalid() -> HTMLResponse:
                return page(
                    request,
                    "model/form.html",
                    form_context(
                        request,
                        model_key,
                        model_admin,
                        form,
                        instance=instance,
                        label=label,
                        pk=key,
                        inlines=inline_bound,
                    ),
                )

            if not form.is_valid or not inlines_ok:
                response = invalid()
                await uow.rollback()
                return response

            # Honoured only where the admin offers it. The value is whatever the
            # browser posted, and a create reached by adding `_save=asnew` to a
            # form that never showed the button is a write the project did not
            # agree to expose.
            as_new = model_admin.save_as and submitted.get(SAVE_PARAM) == SAVE_AS_NEW
            written: Any = instance

            try:
                if as_new:
                    # The edited values become a new row; the one they were
                    # loaded from is not written at all. No inline plans: the
                    # options refuse `save_as` beside `inlines`, because the
                    # posted children belong to the original.
                    await emit_write(request, Hook.BEFORE_CREATE, model_key, cleaned)
                    written = await adapter.create(cleaned)
                else:
                    await emit_write(request, Hook.BEFORE_UPDATE, model_key, instance, cleaned)
                    await adapter.update(instance, cleaned)
                    for plan in inline_plans:
                        await apply_inline_set(
                            plan,
                            adapter=fort.backend.adapter(
                                plan.inline.model, uow, key=plan.inline.spec.key
                            ),
                            parent=instance,
                            spec=plan.inline.spec,
                        )
                label = adapter.label_for(written)
                key = adapter.primary_key_of(written)
                # Explicit rather than left to the context manager: a constraint
                # the database checks at commit has to be catchable here, or it
                # surfaces as a 500 on a save that looked like any other. It
                # rolls back before it raises, which is why nothing below reads
                # the instance again.
                await uow.commit()
            except (ValidationError, AdapterError) as exc:
                form.non_field_errors.append(exc.message)
                response = invalid()
                await uow.rollback()
                return response

            # After the row is durable, not merely flushed: a file staged during
            # `bind()` must not be left on disk by a transaction that then rolls
            # back, which is a stored path pointing at nothing.
            form.commit_files()

        if as_new:
            await emit_write(request, Hook.AFTER_CREATE, model_key, written)
        else:
            await emit_write(request, Hook.AFTER_UPDATE, model_key, instance, cleaned)

        if request.query_params.get(POPUP_PARAM) == "1":
            return _popup_result(request, renderer, base_context, model_key, key, label)

        translate = translator_for(request)
        # Two literal calls rather than one over a chosen string: the catalogue
        # test finds a sentence by reading the literal passed to translate,
        # and a variable would hide both from it.
        names = {"model": translate(model_admin.singular), "name": label}
        message = (
            translate("{model} “{name}” was created.", **names)
            if as_new
            else translate("{model} “{name}” was saved.", **names)
        )
        return redirect(
            _after_save(
                None if as_new else submitted.get(SAVE_PARAM),
                record=object_url(model_key, key),
                add=f"{admin_url}/{model_key}/add",
                listing=list_url(model_key),
            ),
            notices.success(translate(message, model=translate(model_admin.singular), name=label)),
        )

    @router.get(
        "/{model_key}/{object_key}/delete", response_class=HTMLResponse, name="fastfort:delete"
    )
    async def delete_confirm(request: Request, model_key: str, object_key: str) -> Any:
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        soft = model_admin.soft_delete_field is not None

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            instance = await _require_object(adapter, parse_key(model_admin.spec, object_key))
            label = adapter.label_for(instance)
            key = adapter.primary_key_of(instance)
            # An account this deployment protects never reaches the confirmation
            # page: offering the button and refusing the press is worse than
            # saying so on the way in.
            refusal = guard.delete_refusal(model_key, instance)
            if refusal:
                message = translator_for(request)(refusal)
                return redirect(object_url(model_key, key), notices.danger(message))
            # What else this takes with it, counted before anything is written.
            # "This cannot be undone" is not a confirmation on its own; the
            # question people have is what happens to the rows underneath --
            # a question a soft delete has no answer to, because the row has
            # not actually left the table and nothing pointing at it needs to
            # move. Asking `deletion_plan` for a soft-deleted row would still
            # answer truthfully, but it would be answering a question this
            # page no longer needs to ask.
            plan = await adapter.deletion_plan([instance]) if not soft else None

        delete_translate = translator_for(request)
        delete_model_title = model_admin.title
        delete_model_singular = model_admin.singular

        return page(
            request,
            "model/delete.html",
            base_context(request, model_key)
            | {
                "page_title": delete_translate("Delete {name}", name=label),
                "model_title": delete_model_title,
                "model_singular": delete_model_singular,
                "breadcrumbs": (
                    {"label": delete_model_title, "url": list_url(model_key)},
                    {"label": label, "url": object_url(model_key, key)},
                    {"label": "Delete", "url": None},
                ),
                "admin": model_admin,
                "label": label,
                "soft_delete": soft,
                "cascades": _cascades(model_admin) if not soft else (),
                "related": _related_groups(fort, plan, admin_url) if plan is not None else (),
                "blocked": plan.blocked if plan is not None else False,
                "action_url": f"{object_url(model_key, key)}delete",
                "cancel_url": object_url(model_key, key),
            },
        )

    @router.post("/{model_key}/{object_key}/delete", name="fastfort:delete-submit")
    async def delete_submit(request: Request, model_key: str, object_key: str) -> Any:
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        soft = model_admin.soft_delete_field is not None

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(list_url(model_key), notices.danger(exc.message))

        translate = translator_for(request)

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            instance = await _require_object(adapter, parse_key(model_admin.spec, object_key))
            # Read before any write. A rollback expires every attribute on every
            # object in the session, and reading one afterwards is a synchronous
            # refresh against an async session -- a crash on the error path,
            # which is the path that most needs to work.
            label = adapter.label_for(instance)
            back = object_url(model_key, adapter.primary_key_of(instance))

            # Checked again here, not only on the confirmation page: the page may
            # have been open for an hour, and the row that protects this one may
            # have arrived since. Without it the delete fails inside the flush and
            # the person gets a constraint violation instead of a sentence.
            refusal = guard.delete_refusal(model_key, instance)
            if refusal:
                return redirect(back, notices.danger(translate(refusal)))

            if not soft:
                plan = await adapter.deletion_plan([instance])
                if plan.blocked:
                    return redirect(back, notices.danger(_protected_message(fort, plan, translate)))

            try:
                # A soft delete emits the delete pair too, not the update pair.
                # It is a write to one column in mechanism and a deletion in
                # intent, and a listener asking "what left this table" wants to
                # hear about it -- the row is still readable either way, which
                # is what a trash view exists to show.
                await emit_write(request, Hook.BEFORE_DELETE, model_key, instance)
                if soft:
                    assert model_admin.soft_delete_field is not None
                    trashed_value, _ = model_admin.soft_delete_values()
                    await adapter.update(instance, {model_admin.soft_delete_field: trashed_value})
                else:
                    await adapter.delete(instance)
                # Explicit, inside the guard: a constraint the database only
                # checks at commit would otherwise be raised on the way out of
                # this block, past every handler that could explain it.
                await uow.commit()
            except AdapterError as exc:
                await uow.rollback()
                return redirect(back, notices.danger(f"Could not delete this row: {exc.message}"))

        # After the commit, and outside the block. A hard-deleted instance is
        # detached from a row that no longer exists, but `expire_on_commit` is
        # off on the project's session factory, so every attribute it held is
        # still readable -- which is exactly what a listener recording what was
        # deleted needs, and would not have if this fired any later.
        await emit_write(request, Hook.AFTER_DELETE, model_key, instance)

        # Two calls rather than one call on a string chosen by a ternary: the
        # completeness check that keeps every literal argument in the
        # catalogues works by scanning source text for the exact shape of a
        # call site, and a string chosen before the call arrives as a plain
        # name rather than that shape, so it would pass unseen and
        # untranslated in nine languages -- as, briefly, this one did.
        success_message = (
            translate(
                "{model} “{name}” was moved to trash.",
                model=translate(model_admin.singular),
                name=label,
            )
            if soft
            else translate(
                "{model} “{name}” was deleted.", model=translate(model_admin.singular), name=label
            )
        )
        return redirect(
            list_url(model_key),
            notices.success(success_message),
        )

    # -- bulk actions -------------------------------------------------------

    @router.post("/{model_key}/action", name="fastfort:action")
    async def run_action(request: Request, model_key: str) -> Any:
        """Run one bulk action over the selected rows.

        Without this, clearing out fifty rows is fifty confirmations. Rows are
        named by primary key in the body rather than by a filter in the URL: an
        action that re-ran the current query server-side would act on whatever
        matched at that moment, which is not necessarily what was on screen when
        the boxes were ticked.
        """
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        target = list_url(model_key)

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(target, notices.danger(exc.message))

        submitted = await request.form()
        name = str(submitted.get("action", ""))
        keys = [str(value) for value in submitted.getlist("keys")]

        if not keys:
            return redirect(target, notices.info("Nothing was selected."))

        offered = {spec.name for spec in model_admin.action_specs()}
        if name not in offered:
            return redirect(target, notices.danger("That action is not available here."))

        # A bulk edit is a question before it is a write: which field, and to
        # what. Answered on its own page rather than in a popover on the bar,
        # so the whole thing works with scripting off -- the same shape as the
        # delete confirmation, and the same shape Django's own
        # intermediate-page actions take.
        if name == EDIT_ACTION:
            return page(
                request,
                "model/bulk_edit.html",
                base_context(request, model_key)
                | {
                    "page_title": translator_for(request)("Edit selected"),
                    "model_title": model_admin.title,
                    "breadcrumbs": (
                        {"label": model_admin.title, "url": list_url(model_key)},
                        {"label": "Edit selected", "url": None},
                    ),
                    "admin": model_admin,
                    "keys": keys,
                    "fields": [
                        {"name": field_name, "label": model_admin.spec.field(field_name).label}
                        for field_name in model_admin.bulk_editable
                    ],
                    "action_url": f"{admin_url}/{model_key}/bulk-edit",
                    "cancel_url": list_url(model_key),
                },
            )

        # Collected inside the transaction, emitted after it: an `AFTER_*` that
        # fired before the commit would announce a change that a later row in
        # the same batch could still roll back.
        written: list[tuple[Hook, str, Any]] = []

        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            objects = []
            for raw in keys:
                found = await adapter.get(parse_key(model_admin.spec, raw))
                if found is not None:
                    objects.append(found)

            if not objects:
                return redirect(target, notices.info("Those rows no longer exist."))

            try:
                if name == DELETE_ACTION:
                    soft = model_admin.soft_delete_field is not None

                    # Protected accounts are dropped from the selection rather
                    # than failing it: someone who ticked forty rows and one
                    # protected account meant to delete the forty. Applies
                    # whether the delete is soft or hard -- a protection this
                    # deployment grants an account is not a statement about
                    # cascades, so a soft delete does not bypass it.
                    objects, refused = guard.deletable(model_key, objects)
                    if not objects:
                        return redirect(target, notices.danger(translator_for(request)(refused)))

                    if not soft:
                        # The same check the single-row delete makes. A bulk
                        # delete is where it matters most: half the rows
                        # going and the rest failing on a foreign key is the
                        # worst possible outcome, and it is what happens
                        # without this. Not asked at all for a soft delete --
                        # the rows never leave the table, so nothing pointing
                        # at them needs to cascade.
                        plan = await adapter.deletion_plan(objects)
                        if plan.blocked:
                            return redirect(
                                target,
                                notices.danger(
                                    _protected_message(fort, plan, translator_for(request))
                                ),
                            )

                    for obj in objects:
                        await emit_write(request, Hook.BEFORE_DELETE, model_key, obj)
                        written.append((Hook.AFTER_DELETE, model_key, obj))

                    if soft:
                        assert model_admin.soft_delete_field is not None
                        trashed_value, _ = model_admin.soft_delete_values()
                        for obj in objects:
                            await adapter.update(
                                obj, {model_admin.soft_delete_field: trashed_value}
                            )
                        verb = "were moved to trash" if len(objects) != 1 else "was moved to trash"
                    else:
                        for obj in objects:
                            await adapter.delete(obj)
                        verb = "were deleted" if len(objects) != 1 else "was deleted"
                    counted = (
                        f"{len(objects)} {model_admin.title.lower()} {verb}."
                        if len(objects) != 1
                        else f"One {model_admin.singular.lower()} {verb}."
                    )
                    # The refusal rides along with the count, so the number in
                    # the notice is never a surprise.
                    message = (
                        notices.warning(f"{counted} {translator_for(request)(refused)}")
                        if refused
                        else notices.success(counted)
                    )
                elif name == RESTORE_ACTION:
                    assert model_admin.soft_delete_field is not None
                    _, restored_value = model_admin.soft_delete_values()
                    # The update pair, not a pair of its own: restoring writes
                    # the same column back and there is no `Hook.RESTORED` to
                    # emit. `changes` names the column, so a listener can tell
                    # this apart from any other update.
                    change = {model_admin.soft_delete_field: restored_value}
                    for obj in objects:
                        await emit_write(request, Hook.BEFORE_UPDATE, model_key, obj, change)
                        written.append((Hook.AFTER_UPDATE, model_key, obj))
                        await adapter.update(obj, {model_admin.soft_delete_field: restored_value})
                    message = notices.success(
                        f"{len(objects)} {model_admin.title.lower()} were restored."
                        if len(objects) != 1
                        else f"One {model_admin.singular.lower()} was restored."
                    )
                elif name == REVOKE_ACTION:
                    # Written here rather than through `fort.api_tokens.revoke`,
                    # which opens a unit of work of its own: these rows are
                    # already live in this one, and a nested transaction would
                    # break the all-or-nothing an action promises.
                    now = dt.datetime.now(dt.UTC)
                    for obj in objects:
                        await emit_write(request, Hook.BEFORE_UPDATE, model_key, obj, {})
                        written.append((Hook.AFTER_UPDATE, model_key, obj))
                        await adapter.update(obj, {"revoked_at": now})
                    message = notices.success(
                        f"{len(objects)} tokens were revoked."
                        if len(objects) != 1
                        else "One token was revoked."
                    )
                else:
                    handler = model_admin.action_handler(name)
                    if handler is None:
                        return redirect(
                            target, notices.danger("That action is not available here.")
                        )
                    outcome = await handler(adapter, tuple(objects))
                    message = notices.success(str(outcome) if outcome else "Done.")
                # Inside the guard, so a constraint the database defers to commit
                # is reported as a failed action rather than raised on the way
                # out of this block, where nothing is left to explain it. An
                # action either applies to every selected row or to none.
                await uow.commit()
            except (AdapterError, ValidationError) as exc:
                await uow.rollback()
                return redirect(target, notices.danger(f"The action failed: {exc.message}"))

        # One event per row, after the whole batch is durable. A custom
        # `@admin.action` writes through the adapter itself and is not
        # instrumented here -- it knows what it did and can emit its own.
        await emit_writes(request, written)

        return redirect(target, message)

    @router.post("/{model_key}/list-edit", name="fastfort:list-edit")
    async def list_edit_submit(request: Request, model_key: str) -> Any:
        """Save every cell edited in place on the list.

        One request for the whole table rather than one per cell. A control
        that posted on its own would need script to submit it, and the point
        of rendering the table as a form is that it does not.

        Only rows whose controls actually arrived are touched, and only the
        columns `list_editable` named -- a name posted for anything else is
        ignored rather than written, the same rule `bulk_editable` follows.
        """
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        # Back to the list the edit was made on, filters and page intact.
        target = _with_params(list_url(model_key), _flat_params(request), {})

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(target, notices.danger(exc.message))

        if not model_admin.list_editable:
            return redirect(target, notices.danger("Nothing here is editable in place."))

        submitted = await request.form()
        editable = set(model_admin.list_editable)

        # `key -> {column: raw}`, gathered from the flat names the form posts.
        pending: dict[str, dict[str, str]] = {}
        for name in submitted:
            raw_key, separator, column = str(name).rpartition(CELL_SEPARATOR)
            if not separator or column not in editable:
                continue
            pending.setdefault(raw_key, {})[column] = str(submitted.get(name, ""))

        # A checkbox posts nothing when unticked, so a row that carried one has
        # to be told the absence means False. Which rows those are is read off
        # the keys already gathered -- a row nobody edited posts nothing at all
        # and must stay untouched.
        checkboxes = [
            column
            for column in editable
            if widget_for(model_admin.spec.field(column)) == "checkbox"
        ]
        if checkboxes:
            for raw_key in list(pending):
                for column in checkboxes:
                    pending[raw_key].setdefault(column, "")

        if not pending:
            return redirect(target, notices.info("Nothing was changed."))

        translate = translator_for(request)
        written: list[tuple[Hook, str, Any]] = []
        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            changed = 0
            try:
                for raw_key, values in pending.items():
                    found = await adapter.get(parse_key(model_admin.spec, raw_key))
                    if found is None:
                        continue
                    cleaned: dict[str, Any] = {}
                    for column, raw in values.items():
                        field_spec = model_admin.spec.field(column)
                        cleaned[column] = (
                            bool(raw)
                            if widget_for(field_spec) == "checkbox"
                            else parse_value(raw, field_spec)
                        )
                    await emit_write(request, Hook.BEFORE_UPDATE, model_key, found, cleaned)
                    written.append((Hook.AFTER_UPDATE, model_key, found))
                    await adapter.update(found, cleaned)
                    changed += 1
                # All the rows or none: a table half-saved is worse than one
                # that refused, because nothing on screen says which half.
                await uow.commit()
            except (ValidationError, AdapterError, ValueError) as exc:
                await uow.rollback()
                message = getattr(exc, "message", str(exc))
                return redirect(
                    target,
                    notices.danger(
                        translate("The edit failed: {message}", message=translate(message))
                    ),
                )

        await emit_writes(request, written)

        return redirect(
            target,
            notices.success(
                translate("{count} rows were updated.", count=changed)
                if changed != 1
                else translate("One row was updated.")
            ),
        )

    @router.post("/{model_key}/bulk-edit", name="fastfort:bulk-edit")
    async def bulk_edit_submit(request: Request, model_key: str) -> Any:
        """Apply one field's new value to every selected row.

        A separate route from `/action` because it answers a different
        question: `/action` is told what to do and to which rows, while this
        arrives from a page that has already asked which field and what value.
        """
        translate = translator_for(request)
        model_admin = _require_admin(admin_for, model_key)
        entry = fort.registry.entry_for_key(model_key)
        target = list_url(model_key)

        try:
            await verify_csrf(request)
        except SecurityError as exc:
            return redirect(target, notices.danger(exc.message))

        submitted = await request.form()
        field_name = str(submitted.get("field", ""))
        keys = [str(value) for value in submitted.getlist("keys")]

        # Checked against the declaration, not against the spec: a field that
        # is writable but was never named in `bulk_editable` must not become
        # settable by posting its name.
        if field_name not in model_admin.bulk_editable:
            return redirect(target, notices.danger("That field cannot be edited in bulk."))
        if not keys:
            return redirect(target, notices.info("Nothing was selected."))

        field_spec = model_admin.spec.field(field_name)
        raw = str(submitted.get("value", ""))
        try:
            # A checkbox posts nothing when unticked, so its absence is False
            # rather than "leave alone" -- there is no third state to mean the
            # latter on a control that is one box.
            value = (
                bool(submitted.get("value"))
                if widget_for(field_spec) == "checkbox"
                else parse_value(raw, field_spec)
            )
        except ValueError as exc:
            return redirect(target, notices.danger(str(exc)))

        written: list[tuple[Hook, str, Any]] = []
        async with fort.backend.unit_of_work() as uow:
            adapter = fort.backend.adapter(entry.model, uow, key=model_key)
            changed = 0
            try:
                for key in keys:
                    found = await adapter.get(parse_key(model_admin.spec, key))
                    if found is None:
                        continue
                    await emit_write(
                        request, Hook.BEFORE_UPDATE, model_key, found, {field_name: value}
                    )
                    written.append((Hook.AFTER_UPDATE, model_key, found))
                    await adapter.update(found, {field_name: value})
                    changed += 1
                # Inside the guard, so a constraint the database defers to
                # commit is reported as a failed edit rather than raised on
                # the way out. All the rows or none of them.
                await uow.commit()
            except (AdapterError, ValidationError) as exc:
                await uow.rollback()
                return redirect(
                    target,
                    notices.danger(
                        translate("The edit failed: {message}", message=translate(exc.message))
                    ),
                )

        await emit_writes(request, written)

        translate = translator_for(request)
        return redirect(
            target,
            notices.success(
                translate("{count} rows were updated.", count=changed)
                if changed != 1
                else translate("One row was updated.")
            ),
        )

    public.include_router(build_auth_router(fort, auth, renderer))
    public.include_router(router)
    return public


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------


def _dashboard_window(request: Request, admin_settings: Any) -> tuple[int, bool]:
    """How many days the dashboard covers, and whether the request asked.

    `?days=` is raw query-string input reaching a page whose every widget costs
    one query per day, so it is checked against the deployment's own allow-list
    rather than clamped to a range: eleven cards times a free-form 365 is four
    thousand queries from one address, and a clamp would happily serve it.
    Anything not on the list -- a typo, a crawler, somebody trying it on -- is
    not an error, it is just the default window, because a 400 on the front page
    of an admin is a worse answer than the page it was already going to show.

    The second value is what `Context.window` needs to tell "the page's default"
    from "this is what was asked for". Only a value on the list counts as
    asking: falling back must not make every pinned widget think it was
    overridden.
    """
    default = int(admin_settings.dashboard_days)
    allowed = tuple(admin_settings.dashboard_ranges)
    raw = request.query_params.get("days")
    if not raw or not allowed:
        return default, False
    try:
        asked = int(raw)
    except ValueError:
        return default, False
    return (asked, True) if asked in allowed else (default, False)


#: HTML input types, keyed by widget name. Kept beside the widget map rather than
#: in the template, so adding a widget touches one file.
#:
#: Only widgets the generic `<input>` branch in `_widgets.html` actually
#: renders belong here -- "tags", "keyvalue", "range" and "geometry" draw their
#: own markup and never reach this lookup. A name this dict does not carry
#: still renders: `generic_control` reads it with `.get(field.widget, "text")`,
#: which is the fix for the crash this dict used to cause (see the widget's own
#: comment in `widgets.py`) -- so a project's `register_widget()` name degrades
#: to a plain text box instead of a 500 until it ships a template partial.
#: Separates a row's key from a column's name in an in-place edit's control:
#: `12~ab-stock`. A hyphen, and the key is *not* URL-quoted -- a composite key
#: already joins on `~`, and quoting it here would make the submitted name
#: disagree with the one `parse_key` reads back.
CELL_SEPARATOR = "-"

INPUT_TYPES = {
    "text": "text",
    "number": "number",
    "decimal": "number",
    "money": "number",
    "date": "date",
    "datetime": "datetime-local",
    "time": "time",
    "duration": "text",
    "email": "email",
    "url": "url",
    "password": "password",
    "inet": "text",
    "mac": "text",
    "bits": "text",
}


def _require_admin(admin_for: Any, model_key: str) -> ModelAdmin:
    """Resolve a model key, or 404. A stale bookmark is not a server error."""
    try:
        return admin_for(model_key)  # type: ignore[no-any-return]
    except RegistrationError as exc:
        raise HTTPException(
            status_code=404, detail=f"No admin is registered for {model_key!r}."
        ) from exc


async def _require_object(adapter: Any, key: tuple[Any, ...]) -> Any:
    """Load a row, or 404.

    Deliberately 404 and not 403 when a row exists but is filtered out of the
    caller's queryset: confirming existence to someone who may not see it is an
    information leak.
    """
    try:
        instance = await adapter.get(key)
    except (ValidationError, ObjectNotFound) as exc:
        raise HTTPException(status_code=404, detail="No such object.") from exc
    if instance is None:
        raise HTTPException(status_code=404, detail="No such object.")
    return instance


async def _materialize(value: str | UploadFile, media: MediaSettings) -> str | UploadedFile:
    """A submitted value, read into memory once.

    A file input's value is an `UploadFile` -- a handle onto the request body,
    not the bytes themselves -- so it has to be read here, inside the one
    `async def` on this path. `Form.bind` is synchronous and knows nothing
    about `multipart/form-data`; by the time a value reaches it, "this field is
    a file" is `UploadedFile`, not a fact about the transport.

    Read one byte past `upload_limit` rather than the whole thing: enough to
    tell `Form.bind` the upload is over the limit without first having to buffer
    all of one that is -- a multi-gigabyte file must not sit fully in memory
    only to be rejected afterwards.
    """
    if isinstance(value, UploadFile):
        content = await value.read(media.upload_limit + 1)
        await value.close()
        return UploadedFile(filename=value.filename or "", content=content)
    return str(value)


async def _form_data(request: Request, media: MediaSettings) -> dict[str, Any]:
    """Read a submitted form, keeping repeated keys as lists.

    A multi-select posts the same name several times, and a plain dict would keep
    only the last value.
    """
    raw = await request.form()
    data: dict[str, Any] = {}
    for name in raw:
        values = [await _materialize(value, media) for value in raw.getlist(name)]
        data[name] = values if len(values) > 1 else values[0]
    return data


def _cascades(admin: ModelAdmin) -> tuple[str, ...]:
    """Relations whose rows go with this one, as the *spec* declares them.

    A hint, printed on the buttons that delete without leaving the page. It costs
    no query, which is why it is what the list and the form can afford; the
    counted, per-row answer is on the confirmation page, from `deletion_plan`.
    """
    return tuple(
        field.label
        for field in admin.spec
        if field.relation is not None and field.relation.cascade_delete
    )


def _related_groups(fort: FastFort, plan: DeletionPlan, admin_url: str) -> list[dict[str, Any]]:
    """A deletion plan as the confirmation page renders it.

    A related model's own admin has the better name for it -- read off the
    registered class rather than by instantiating one, which would cost an
    introspection per group. A model with no admin page keeps the name the
    adapter derived and gets no link, which is normal: plenty of tables are
    pointed at without having a page.
    """
    groups: list[dict[str, Any]] = []

    for row in plan.related:
        entry = fort.registry.get_by_key(row.model_key) if row.model_key else None
        groups.append(
            {
                "effect": row.effect.value,
                "title": _title_of(entry.admin, entry.key) if entry else row.label,
                "field": row.field,
                "count": row.count,
                # A count that stopped at the cap is shown as "1000+", never as a
                # total: a warning that understates what it is warning about is
                # worse than no number at all.
                "truncated": row.truncated,
                "samples": list(row.samples),
                "more": row.more,
                "url": f"{admin_url}/{row.model_key}/" if entry else "",
            }
        )

    return groups


def _protected_message(fort: FastFort, plan: DeletionPlan, translate: Translator) -> str:
    """Why a delete was refused, naming what is holding it.

    "Integrity error" tells nobody which row to go and fix. This names the model
    and how many of its rows require this one, which is the whole of what has to
    happen before the delete can go through.
    """
    named: list[str] = []
    for row in plan.protected:
        entry = fort.registry.get_by_key(row.model_key) if row.model_key else None
        # "1 products" is what naming the model only in the plural reads as, and
        # a count of one is the commonest case there is.
        if row.count == 1 and not row.truncated:
            name = _singular_of(entry.admin, entry.key) if entry else row.singular
            named.append(f"1 {name.lower()}")
            continue
        plural = _title_of(entry.admin, entry.key) if entry else row.label
        named.append(f"{row.count}{'+' if row.truncated else ''} {plural.lower()}")

    return translate(
        "This cannot be deleted while other records require it: {records}.",
        records=", ".join(named),
    )


def _remember(guard: Any, auth: AdminAuth) -> Any:
    """Wrap the gate so the signed-in user and a CSRF token reach the templates.

    Stored on the request scope rather than threaded through every view signature:
    the shell needs them on every page, and a view that does not care should not
    have to mention them.
    """

    async def dependency(request: Request) -> Any:
        user = await guard(request)
        request.scope["fastfort_user"] = user
        request.scope["fastfort_csrf"] = auth.csrf.ensure(
            request.cookies.get(auth.csrf.cookie_name)
        )
        return user

    return dependency


def _user_label(fort: FastFort, user: Any) -> str:
    """How to name the signed-in person in the corner of the page."""
    if user is None:
        return ""
    for attribute in ("full_name", "name", "display_name"):
        value = getattr(user, attribute, None)
        if isinstance(value, str) and value.strip():
            return value
    return _user_identity(fort, user) or "Account"


def _user_identity(fort: FastFort, user: Any) -> str:
    """What they signed in with, shown under their name in the account card.

    Empty when it is unavailable, so the card renders one line rather than a line
    and a gap.
    """
    if user is None:
        return ""
    try:
        return fort.user_config.identity_of(user)
    except Exception:
        return ""


def _flat_params(request: Request) -> dict[str, str]:
    """The query string as a plain mapping, joining repeated keys with commas.

    A checkbox group submits `status__in=new&status__in=paid`, and `dict()` over
    a multidict keeps only the last one -- so ticking three boxes would filter by
    one. Joining matches the form the query layer already parses for `__in`.
    """
    merged: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        merged.setdefault(key, []).append(value)
    return {key: ",".join(values) for key, values in merged.items()}


def _current_path(request: Request) -> str:
    """This request's path with its query string, for a round trip back to it."""
    query = request.url.query
    return f"{request.url.path}?{query}" if query else request.url.path


def _instantiate(admin: Any, spec: ModelSpec) -> ModelAdmin:
    """Accept either a ModelAdmin subclass or an already-built instance."""
    if isinstance(admin, ModelAdmin):
        return admin
    if isinstance(admin, type) and issubclass(admin, ModelAdmin):
        return admin(spec)
    # A registration that predates ModelAdmin still gets a working list view
    # rather than an error, using the spec's own defaults.
    return ModelAdmin(spec)


def _positive_int(raw: str | None, *, default: int) -> int:
    """A page number from the query string, or `default` for anything else."""
    try:
        number = int(raw or "")
    except ValueError:
        return default
    return number if number > 0 else default


#: The badge each kind of entry wears. Colour carries the kind and the word
#: beside it says it, so the page reads the same to somebody who cannot tell
#: the colours apart.
_AUDIT_TONES = {"create": "success", "update": "info", "delete": "danger"}


def _audit_events(
    events: Sequence[Any],
    *,
    admin_for: Any,
    translate: Translator,
    object_url: Any,
    named: bool,
) -> list[dict[str, Any]]:
    """Stored audit entries, shaped for `history.html`.

    Field names become the labels the form uses for them, from the model's
    admin as it is now. A model unregistered since the entry was written keeps
    its raw column names rather than failing the page: the entry still says
    what happened, in slightly plainer words.
    """
    verbs = {
        "create": translate("Created"),
        "update": translate("Changed"),
        "delete": translate("Deleted"),
    }
    shaped: list[dict[str, Any]] = []
    for event in events:
        try:
            model_admin: ModelAdmin | None = admin_for(event.model_key)
        except RegistrationError:
            model_admin = None

        def label_of(name: str, model_admin: ModelAdmin | None = model_admin) -> str:
            if model_admin is None:
                return name
            field = model_admin.spec.get(name)
            return model_admin.field_label(name, field.label if field is not None else name)

        action = str(event.action)
        shaped.append(
            {
                "tone": _AUDIT_TONES.get(action, "info"),
                "verb": verbs.get(action, action),
                "label": event.object_label or event.object_key,
                # No link to a deleted row: its page would be a 404.
                "url": (
                    object_url(event.model_key, event.object_key)
                    if named and object_url is not None and action != "delete"
                    else None
                ),
                "model_title": (
                    _title_of(model_admin, event.model_key) if named and model_admin else ""
                ),
                "user": event.user_label or translate("System"),
                "address": event.address,
                "at": event.at,
                "changes": [
                    {"label": label_of(change.field), "before": change.old, "after": change.new}
                    for change in event.changes
                ],
            }
        )
    return shaped


async def _starred_keys(fort: FastFort, request: Request, model_key: str) -> frozenset[str]:
    """Which rows of this model the signed-in account has starred.

    Empty whenever the feature is off or nobody is signed in, so every caller
    can pass the result straight through without asking which of the two it is.
    """
    if fort.favorites is None:
        return frozenset()
    user = request.scope.get("fastfort_user")
    if user is None:
        return frozenset()
    keys: frozenset[str] = await fort.favorites.starred_keys(user=user, model_key=model_key)
    return keys


def _navigation(fort: FastFort, list_url: Any) -> list[dict[str, Any]]:
    """The sidebar, grouped by the namespace half of each registry key."""
    return [
        {
            "label": _group_of(entries[0].admin if entries else None, name),
            # Deliberately not "items": Jinja would resolve `group.items` to
            # dict.items and iterate a bound method.
            "entries": [
                {
                    "key": entry.key,
                    "title": _title_of(entry.admin, entry.key),
                    "url": list_url(entry.key),
                    # Read off the class rather than an instance: the sidebar is
                    # built on every page and instantiating a ModelAdmin needs the
                    # spec, which needs a round trip to the database.
                    "icon": getattr(entry.admin, "icon", None),
                }
                for entry in entries
            ],
        }
        for name, entries in fort.registry.grouped().items()
    ]


def _palette_entries(fort: FastFort, list_url: Any, translate: Translator) -> list[dict[str, Any]]:
    """Everything Ctrl+K can jump to."""
    return [
        {
            "label": _title_of(entry.admin, entry.key),
            "group": _group_of(entry.admin, name),
            "url": list_url(entry.key),
            "icon": getattr(entry.admin, "icon", None) or "list",
            "hint": entry.key,
        }
        for name, entries in fort.registry.grouped().items()
        for entry in entries
    ]


def _ui_text(translate: Translator) -> dict[str, str]:
    """Strings the browser-side widgets produce on their own.

    Handed over as data attributes rather than compiled into the script, because
    the script is one cached file for every language and the page is not.
    """
    return {
        "search": translate("Search…"),
        "no-results": translate("No results"),
        "selected": translate("selected"),
        "clear": translate("Clear"),
        "cancel": translate("Cancel"),
        "delete": translate("Delete"),
        "loading": translate("Loading…"),
        "choose": translate("Choose…"),
        "showing": translate("Showing the first {n}. Keep typing to narrow it down."),
        # The calendar draws its month and weekday names from `Intl` wherever
        # the browser has them, and from these where it does not. Chromium ships
        # no date symbols for Uzbek -- one of the eleven languages the admin
        # speaks -- and falls back to CLDR root, where September is "M09" and
        # the weekdays are English, under a page that is otherwise Uzbek. The
        # script decides which source to use; the server cannot know what the
        # browser has, so it always sends these.
        "months": translate(
            "January,February,March,April,May,June,July,August,September,October,November,December"
        ),
        # Indexed from Sunday, because that is what `Date.getDay()` returns.
        # Which day the week is drawn from is a separate question, and `Intl`
        # answers it.
        "weekdays": translate("Sunday,Monday,Tuesday,Wednesday,Thursday,Friday,Saturday"),
        "today": translate("Today"),
        # A datetime picker sets the clock too, and "Today" is the wrong word
        # for a button that does that.
        "now": translate("Now"),
        "done": translate("Done"),
        "previous": translate("Previous"),
        "next": translate("Next"),
        "days": translate("Days"),
        "hours": translate("Hours"),
        "minutes": translate("Minutes"),
        "seconds": translate("Seconds"),
        "zoom-in": translate("Zoom in"),
        "zoom-out": translate("Zoom out"),
        "my-location": translate("My location"),
        # The upload card. A file's size is rendered as a number and a unit the
        # script formats itself, because "MB" is one of the few strings that is
        # the same in every language the admin speaks.
        "choose-file": translate("Choose a file"),
        "or-drop-it": translate("or drop it here"),
        "replace": translate("Click to replace"),
        "remove": translate("Remove"),
        "undo": translate("Undo"),
        "too-large": translate("Too large"),
        "wrong-type": translate("Not an image"),
        # The key/value (HSTORE), tag (ARRAY) and JSON editors, which live in
        # `fastfort-data.js` rather than the everyday bundle. They read these
        # off `<html>` exactly like every widget above, because `t()` reaches
        # them through the kit the main script publishes -- one table of
        # strings for every bundle, not one per file.
        "add": translate("Add"),
        "key": translate("Key"),
        "value": translate("Value"),
        "format": translate("Format"),
        "from": translate("From"),
        "to": translate("To"),
        "bounds": translate("Bounds"),
        "invalid-address": translate("Invalid address"),
        # The star on a list row, relabelled in place when a press is answered
        # without reloading the page -- so the new tooltip has to come from
        # here, not from the template that drew the old one.
        "add-favourite": translate("Add to favourites"),
        "remove-favourite": translate("Remove from favourites"),
        "failed": translate("Something went wrong"),
    }


def _extra_scripts(form: Form) -> tuple[str, ...]:
    """The bundles this form's controls need, beyond the everyday one.

    Read off the widgets actually rendered rather than off the model's fields:
    a geometry column a `ModelAdmin` marked read-only draws no map, and asking
    the browser for the map editor anyway is exactly the download this split
    exists to avoid.

    Ordered rather than a set, so the same page produces the same tags in the
    same order on every request -- a `<script>` list that reshuffles between
    responses defeats the browser cache it is trying to use.
    """
    wanted = {_WIDGET_SCRIPTS[f.widget] for f in form.fields if f.widget in _WIDGET_SCRIPTS}
    return tuple(name for name in ("fastfort-data.js", "fastfort-geo.js") if name in wanted)


def _title_of(admin: Any, key: str) -> str:
    """A sidebar label without needing the spec, which needs a database round trip."""
    declared = getattr(admin, "verbose_name_plural", None)
    if isinstance(declared, str) and declared:
        return declared
    return key.split(".", 1)[-1].replace("_", " ").title() + "s"


def _singular_of(admin: Any, key: str) -> str:
    """`_title_of`'s counterpart, for a sentence that names one row."""
    declared = getattr(admin, "verbose_name", None)
    if isinstance(declared, str) and declared:
        return declared
    return key.split(".", 1)[-1].replace("_", " ").title()


def _group_of(admin: Any, name: str) -> str:
    """A sidebar heading, honouring a declared `group_name`."""
    declared = getattr(admin, "group_name", None)
    if isinstance(declared, str) and declared:
        return declared
    return name.replace("_", " ").title()


def _drill_params(
    field: str | None, params: dict[str, str], controls: list[dict[str, Any]]
) -> list[tuple[str, str]]:
    """The drilled span as hidden inputs for the toolbar form.

    Without them a search typed while looking at October searched every year:
    the form submits only its own inputs. A bound the filter panel already
    renders as a control of its own is left out, or the form would post the
    name twice and the query layer would keep whichever came last.
    """
    if field is None:
        return []
    shown = {control.get("from_name") for control in controls} | {
        control.get("to_name") for control in controls
    }
    names = (f"{field}__gte", f"{field}__lt")
    return [(name, params[name]) for name in names if params.get(name) and name not in shown]


def _with_params(base: str, existing: dict[str, str], changes: dict[str, str | None]) -> str:
    """Build a URL that keeps the current view and changes one thing.

    Sorting must not drop the active search, and paging must not drop the sort.
    """
    merged = {key: value for key, value in existing.items() if value != ""}
    for key, value in changes.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return f"{base}?{urlencode(merged)}" if merged else base


def _column_headers(
    spec: ModelSpec,
    columns: tuple[str, ...],
    query: ListQuery,
    params: dict[str, str],
    base: str,
    translate: Translator,
    admin: ModelAdmin | None = None,
) -> list[dict[str, Any]]:
    active = {sort.field: sort for sort in query.ordering}
    headers: list[dict[str, Any]] = []

    for name in columns:
        field = spec.get(name)
        # Translated here rather than in the template: a column header comes from
        # the project's model, so leaving it untranslated is what makes an admin
        # appear half in one language and half in another. A label the admin
        # declared per language wins; otherwise the catalogue gets a go at the
        # spec's own label.
        source = field.label if field else name.replace("_", " ").capitalize()
        label = admin.field_label(name, source) if admin is not None else source
        sortable = name in spec.sortable_fields

        state = "none"
        if name in active:
            state = "descending" if active[name].descending else "ascending"

        sort_url = None
        if sortable:
            # Clicking a sorted column reverses it; clicking a new one sorts
            # ascending. Paging resets, because page 7 of a different order is
            # meaningless.
            token = SortSpec(name, descending=state == "ascending").as_token()
            sort_url = _with_params(base, params, {"o": token, "p": None})

        headers.append({"name": name, "label": label, "sort_state": state, "sort_url": sort_url})

    return headers


def _rows(
    admin: ModelAdmin,
    spec: ModelSpec,
    items: tuple[Any, ...],
    columns: tuple[str, ...],
    base: str,
    media_url: str = "",
    starred: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    links = admin.link_columns()
    # An image column in `list_display` used to print its stored path, which is
    # a string nobody reads and the one thing a picture answers instantly --
    # "which of these is the right product". The widget the *form* would draw is
    # the authority here, so a plain `String` that `formfield_overrides` retyped
    # as an image gets a thumbnail too; the column type alone could not know.
    images = {
        field.name
        for field in spec
        if field.type is FieldType.IMAGE or admin.widget_override(field) == "image"
    }
    rows: list[dict[str, Any]] = []

    for obj in items:
        raw_key = "~".join(str(getattr(obj, name)) for name in spec.primary_key)
        key = quote(raw_key, safe="")
        change_url = f"{base}/{key}/"
        cells = []
        for name in columns:
            field = spec.get(name)
            value = admin.cell(obj, name)
            # Only when there is something to show: an empty path would be a
            # broken-image icon in every row that has no picture yet.
            thumb = f"{media_url}/{value}" if name in images and media_url and value else None
            # In-place editing. The control's name carries the row's key, so
            # one form over the whole table can say which row each control
            # belongs to -- see `list_edit_submit`.
            editable: dict[str, Any] = {
                "editable": False,
                "input_name": "",
                "input_widget": "",
                "input_value": "",
                "choices": (),
            }
            if field is not None and name in admin.list_editable:
                editable = {
                    "editable": True,
                    "input_name": f"{raw_key}{CELL_SEPARATOR}{name}",
                    "input_widget": widget_for(field),
                    "input_value": render_value(getattr(obj, name, None), field),
                    "choices": field.choices,
                }

            cells.append(
                {
                    "value": value,
                    "boolean": field is not None and field.type is FieldType.BOOLEAN,
                    "numeric": field is not None and field.type in _NUMERIC_TYPES,
                    "image": name in images,
                    "thumb": thumb,
                    # The first column links to the row, which is how people
                    # expect to open a record from a table.
                    "url": change_url if name in links else None,
                    **editable,
                }
            )
        rows.append(
            {
                "cells": cells,
                # Unquoted: this one goes into a form field, not a URL, and
                # quoting it there would make the action endpoint look up a key
                # that has been escaped twice.
                "key": raw_key,
                # Named in the delete confirmation, so it says what is about to
                # go rather than "this row".
                "label": str(obj),
                "edit_url": change_url,
                "delete_url": f"{change_url}delete",
                # Resolved from one set fetched for the whole page. Asking per
                # row would be a query per row to draw a table.
                "starred": raw_key in starred,
            }
        )

    return rows


async def _filter_controls(
    spec: ModelSpec,
    admin: ModelAdmin,
    params: dict[str, str],
    adapter: Any,
    relation_limit: int = 20,
    translate: Translator | None = None,
    autocomplete_url: str = "",
    target_search_fields: dict[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Build a control for each declared filter.

    Booleans and enumerations become a dropdown from what the spec already knows.
    Dates become a pair of bounds, because "created this month" is the question
    people actually ask of a date column. A relation becomes a dropdown of its
    target's rows -- and past the cap it becomes a searching one rather than
    disappearing, which is what it used to do: a filter that silently vanishes
    once a table grows is worse than no filter at all, because the person who set
    it up saw it working.
    """
    controls: list[dict[str, Any]] = []
    label_of = translate or Translator()
    target_search_fields = target_search_fields or {}

    for name in admin.list_filter:
        field = spec.get(name)
        if field is None:
            continue

        label = admin.field_label(name, field.label)

        if field.type in {FieldType.DATE, FieldType.DATETIME}:
            from_value = params.get(f"{name}__gte", "")
            to_value = params.get(f"{name}__lte", "")
            controls.append(
                {
                    "kind": "range",
                    "name": name,
                    "label": label,
                    "from_name": f"{name}__gte",
                    "to_name": f"{name}__lte",
                    "from_value": from_value,
                    "to_value": to_value,
                    "input_type": "date" if field.type is FieldType.DATE else "datetime-local",
                    # Nobody types two dates to ask "this month". The presets are
                    # what a date filter is used for; the two boxes are the
                    # escape hatch for the case they do not cover.
                    "presets": _date_presets(
                        name,
                        from_value,
                        to_value,
                        with_time=field.type is FieldType.DATETIME,
                        translate=label_of,
                    ),
                }
            )
            continue

        if field.type in _BOUNDED_FILTER_TYPES:
            # The same two-bound control the dates get, without the presets --
            # there is no "this month" for a price. Offered because the
            # alternative for a number is an exact match, and nobody has ever
            # wanted to filter a price list to exactly 19.99; they want under
            # twenty. `__gte`/`__lte` are what the query layer already reads.
            controls.append(
                {
                    "kind": "range",
                    "name": name,
                    "label": label,
                    "from_name": f"{name}__gte",
                    "to_name": f"{name}__lte",
                    "from_value": params.get(f"{name}__gte", ""),
                    "to_value": params.get(f"{name}__lte", ""),
                    "input_type": _BOUNDED_FILTER_TYPES[field.type],
                    "presets": [],
                }
            )
            continue

        # Every value filter is multi-valued. "Show me cancelled *and* refunded"
        # is the normal question, and answering it one value at a time means
        # running the report twice and adding up by hand. The control submits
        # `field__in`, which the query layer already understood; a legacy
        # single-value `?field=x` link still works and still shows as selected.
        chosen = _selected_values(params, name)
        options: tuple[tuple[str, str], ...]
        url = ""

        if field.type is FieldType.BOOLEAN:
            options = (("1", label_of("Yes")), ("0", label_of("No")))
        elif field.choices:
            options = tuple((str(choice.value), label_of(choice.label)) for choice in field.choices)
        elif field.is_relation and not field.type.is_multi_valued:
            found = await adapter.related_choices(
                name, "", limit=relation_limit + 1, search_fields=target_search_fields.get(name, ())
            )
            if len(found) > relation_limit:
                # Too many to send. The control searches the server instead, and
                # carries only the rows currently selected so that it can show
                # what is filtered rather than an empty box.
                url = f"{autocomplete_url}?field={quote(name)}"
                options = await _selected_relation_options(adapter, name, chosen)
            else:
                options = tuple(
                    (str(choice.value), choice.label or str(choice.value)) for choice in found
                )
        else:
            continue

        if not options and not url:
            continue

        controls.append(
            {
                # "search" renders as a picker backed by the autocomplete
                # endpoint; "choices" as a plain list, which needs no click to
                # read and no request to open.
                "kind": "search" if url else "choices",
                "name": name,
                "param": f"{name}__in",
                "label": label,
                "url": url,
                "choices": [
                    {"value": value, "label": label, "selected": value in chosen}
                    for value, label in options
                ],
            }
        )

    return controls


def _date_presets(
    name: str,
    from_value: str,
    to_value: str,
    *,
    with_time: bool,
    translate: Translator,
) -> list[dict[str, Any]]:
    """The ranges a date column is actually asked for.

    Bounds are inclusive on both ends, which is what `__gte`/`__lte` already
    mean and what "1–31 March" means to a person. A datetime column gets the
    same days, widened to cover the whole of the last one -- without that,
    "today" on a datetime silently excludes everything after midnight, which is
    everything.
    """
    # UTC rather than the server's local zone, because that is the zone the
    # column is stored in: `Form._parse` reads a naive datetime-local as UTC. A
    # "today" computed in a different zone from the one the values are in is off
    # by a day for part of every day.
    today = dt.datetime.now(dt.UTC).date()
    start_of_week = today - dt.timedelta(days=today.weekday())
    start_of_month = today.replace(day=1)
    last_month_end = start_of_month - dt.timedelta(days=1)

    def bounds(first: dt.date, last: dt.date) -> tuple[str, str]:
        if not with_time:
            return first.isoformat(), last.isoformat()
        return f"{first.isoformat()}T00:00", f"{last.isoformat()}T23:59"

    ranges: list[tuple[str, dt.date, dt.date]] = [
        ("Today", today, today),
        ("Yesterday", today - dt.timedelta(days=1), today - dt.timedelta(days=1)),
        ("Last 7 days", today - dt.timedelta(days=6), today),
        ("Last 30 days", today - dt.timedelta(days=29), today),
        ("This week", start_of_week, today),
        ("This month", start_of_month, today),
        ("Last month", last_month_end.replace(day=1), last_month_end),
        ("This year", today.replace(month=1, day=1), today),
    ]

    presets: list[dict[str, Any]] = []
    for label, first, last in ranges:
        low, high = bounds(first, last)
        presets.append(
            {
                "label": translate(label),
                "from_value": low,
                "to_value": high,
                "current": from_value == low and to_value == high,
            }
        )
    return presets


def _selected_values(params: dict[str, str], name: str) -> frozenset[str]:
    """Which values of one filter are currently applied.

    Reads both spellings: `field__in=a,b` is what the control submits, and
    `field=a` is what older links and bookmarks carry.
    """
    values = {value for value in params.get(f"{name}__in", "").split(",") if value}
    single = params.get(name, "")
    if single:
        values.add(single)
    return frozenset(values)


def _active_filters(
    controls: list[dict[str, Any]],
    query: ListQuery,
    params: dict[str, str],
    base: str,
    translate: Translator,
) -> list[dict[str, Any]]:
    """What is currently narrowing the list, stated in words, each undoable.

    Without this the only way to know a filter is on is to read every control,
    and the commonest support question about any admin is "why can I not find
    this row" answered by a filter someone left set three days ago.
    """
    chips: list[dict[str, Any]] = []

    def remove(*names: str) -> str:
        return _with_params(base, params, dict.fromkeys((*names, "p")))

    if query.search:
        chips.append(
            {
                "field": translate("Search"),
                "value": query.search,
                "remove_url": remove("q"),
            }
        )

    for control in controls:
        if control["kind"] == "range":
            bounds = [value for value in (control["from_value"], control["to_value"]) if value]
            if bounds:
                chips.append(
                    {
                        "field": control["label"],
                        "value": " – ".join(bounds),
                        "remove_url": remove(control["from_name"], control["to_name"]),
                    }
                )
            continue

        # One chip per selected value, not one per filter. "Status: 3 selected"
        # tells nobody which three, and removing the lot is a blunter undo than
        # anyone wants.
        for choice in control["choices"]:
            if not choice["selected"]:
                continue
            keep = [
                other["value"]
                for other in control["choices"]
                if other["selected"] and other["value"] != choice["value"]
            ]
            chips.append(
                {
                    "field": control["label"],
                    "value": choice["label"],
                    # Both spellings are dropped: the legacy single-value form
                    # and the multi-value one, or removing one would leave the
                    # other still filtering.
                    "remove_url": _with_params(
                        base,
                        params,
                        {
                            control["name"]: None,
                            control["param"]: ",".join(keep) if keep else None,
                            "p": None,
                        },
                    ),
                }
            )

    return chips


#: Marks a form as opened from a relation field on another form.
POPUP_PARAM = "_popup"

#: The name every save button on a form posts, with what to do after the write
#: as its value. One name rather than Django's `_continue`/`_addanother`/
#: `_saveasnew`, so there is one place that reads it and no combination of
#: several that could disagree. Absent -- Enter pressed in a text box submits
#: without a button -- means the default: stay on the record just written.
SAVE_PARAM = "_save"
SAVE_ADD_ANOTHER = "addanother"
SAVE_TO_LIST = "list"
SAVE_AS_NEW = "asnew"


def _after_save(choice: Any, *, record: str, add: str, listing: str) -> str:
    """Where a successful save goes next, from the button that was pressed.

    Anything unrecognised is the default rather than an error: the value is
    whatever the browser posted, and a stale tab or a hand-written request
    deserves to land on the record it just wrote, not on a 400 after the write.
    """
    if choice == SAVE_ADD_ANOTHER:
        return add
    if choice == SAVE_TO_LIST:
        return listing
    return record


def _relation_links(
    admin_for: Any, model_admin: ModelAdmin, admin_url: str
) -> dict[str, dict[str, str]]:
    """Admin URLs for the target of each relation field.

    This is what lets a foreign key carry the buttons Django puts beside one:
    add a related row without leaving the form you are filling in, or open the
    one already chosen. A target that is not registered gets no entry, and the
    template renders the plain picker.
    """
    links: dict[str, dict[str, str]] = {}

    for field_spec in model_admin.spec:
        if not field_spec.is_relation or field_spec.relation is None:
            continue
        if field_spec.type is FieldType.REVERSE_FK:
            continue
        target = field_spec.relation.target
        try:
            admin_for(target)
        except (RegistrationError, KeyError):
            continue
        links[field_spec.name] = {
            "add": f"{admin_url}/{target}/add",
            "base": f"{admin_url}/{target}",
        }

    return links


def _target_search_fields(admin_for: Any, field_spec: Any) -> tuple[str, ...]:
    """`search_fields` declared by the admin of the relation's target.

    An unregistered target is normal -- a model can be pointed at without having
    a page of its own -- so a miss falls back to the adapter's own guess rather
    than being an error.
    """
    if field_spec.relation is None:
        return ()
    try:
        return tuple(admin_for(field_spec.relation.target).searchable())
    except (RegistrationError, KeyError):
        return ()


def _column_label(spec: ModelSpec, name: str) -> str:
    field = spec.get(name)
    return field.label if field else name.replace("_", " ").capitalize()


def _import_columns(admin: ModelAdmin) -> list[dict[str, Any]]:
    """What the page lists as acceptable columns, with each one's shape.

    The same list the downloadable template is built from, so the page and the
    file cannot disagree about what the import will take.
    """
    return [
        {
            "name": admin.field_label(field.name, field.label),
            "required": field.required,
            "hint": column_hint(field),
        }
        for field in importable_fields(admin.spec, admin)
    ]


async def _resolve_relations(
    adapter: Any,
    admin: ModelAdmin,
    plan: Plan,
    search_fields_of: Callable[[Any], tuple[str, ...]],
) -> None:
    """Turn every relation cell into an identity, or into an error naming the row.

    This is the half `importing.py` cannot do: "is there a category called
    Phones" is a question only the database answers. A cell may hold the
    target's primary key or the label the export wrote for it -- both, because a
    file edited by a person carries names and a file produced by a machine
    carries ids, and refusing either would make one of those two workflows
    impossible.

    Every distinct value is looked up once and cached. A price list of three
    thousand rows across nine categories is nine queries this way and three
    thousand without, and it is the same nine answers either way.
    """
    seen: dict[tuple[str, str], Any] = {}

    for row in plan.rows:
        for name, text in row.relations.items():
            field = admin.spec.field(name)
            if not text:
                # Blank clears the link. A required relation is caught by the
                # database, which is the authority on whether NULL is allowed.
                row.values[name] = [] if field.type.is_multi_valued else None
                continue

            # `split_multi` rather than a comma split: a JSON export writes a
            # real array for a many-valued cell, and splitting `["new", "sale"]`
            # on commas produces two fragments that match nothing.
            wanted = split_multi(text) if field.type.is_multi_valued else [text]
            resolved: list[Any] = []
            for item in wanted:
                if not item:
                    continue
                if (name, item) in seen:
                    cached = seen[(name, item)]
                else:
                    cached = await _lookup_related(adapter, admin, name, item, search_fields_of)
                    seen[(name, item)] = cached
                if cached is _MISSING:
                    plan.errors.append(
                        RowError(
                            row.line,
                            admin.field_label(name, field.label),
                            f"No {field.label.lower()} matches this.",
                            item,
                        )
                    )
                else:
                    resolved.append(cached)

            row.values[name] = (
                resolved if field.type.is_multi_valued else (resolved[0] if resolved else None)
            )


#: A lookup that found nothing, cached so the same missing name is not asked
#: for once per row. `None` cannot stand in for it -- `None` is what a blank
#: cell legitimately means.
_MISSING = object()


async def _lookup_related(
    adapter: Any,
    admin: ModelAdmin,
    name: str,
    text: str,
    search_fields_of: Callable[[Any], tuple[str, ...]],
) -> Any:
    """One relation cell, by the target's own identity or by its label.

    Both, because a file edited by a person carries names and a file produced by
    a machine carries ids, and refusing either would make one of those two
    workflows impossible.

    A value that could be an identity is tried as one first, but only if it
    matches exactly -- a category genuinely called "12" must not be shadowed by
    whichever row happens to have id 12. An ambiguous name resolves to nothing
    rather than to the first match: picking one of two "Phones" categories on
    the person's behalf is a silent wrong answer, and the error names the cell.
    """
    field = admin.spec.field(name)
    matches = await adapter.related_choices(
        name, text, limit=2, search_fields=search_fields_of(field)
    )

    exact = [choice for choice in matches if (choice.label or "").strip().lower() == text.lower()]
    if len(exact) == 1:
        return exact[0].value
    if len(matches) == 1 and not exact:
        return matches[0].value
    if matches:
        # Two rows called the same thing. Picking one on the person's behalf is
        # a silent wrong answer, so the cell is reported instead.
        return _MISSING

    # Nothing matched by label. It may still be an identity -- `related_choices`
    # searches the target's *text* columns, so an id never matches there even
    # when the row exists. Handed through as-is for the adapter to resolve,
    # which is the same path a form's dropdown value takes; a key that does not
    # exist comes back from the write as a `ValidationError` and is reported
    # against this row's line by `_apply_import`.
    if text.isdigit() or _looks_like_uuid(text):
        return text
    return _MISSING


def _looks_like_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


async def _apply_import(
    adapter: Any,
    admin: ModelAdmin,
    plan: Plan,
    announce: Callable[[Hook, Any], Awaitable[None]] | None = None,
) -> int:
    """Write every row, updating where the file carried a key and creating where
    it did not.

    The second half of the validation, and the only half that can see the
    database: a relation given as an identity is resolved here, and a unique
    index or a check constraint has its say here too. Anything that goes wrong
    becomes a `RowError` against the line it came from rather than a request
    that fails with one sentence about the first problem -- which is the same
    report the file pass produces, so the page has one table and not two.

    The caller rolls back when this reports anything. Rows written before the
    failure are part of the same unit of work and go back out with it, which is
    the all-or-nothing this feature promises.

    An unknown key is an error rather than an insert with that key: a file whose
    id column holds a typo would otherwise create a row nobody asked for and
    leave the one that was meant to change untouched.

    `announce` is how the CRUD hooks reach an import without this function
    learning what a request is. It is called before each write and again after
    it; the caller owns the distinction between "before the write" and "after
    the transaction", because only the caller knows when that transaction ends.
    A row that fails validation is announced but never written -- which is the
    same thing a `BEFORE_*` listener sees on any other failed write.
    """
    written = 0
    for row in plan.rows:
        try:
            if row.key is None:
                if announce is not None:
                    await announce(Hook.BEFORE_CREATE, row.values)
                created = await adapter.create(row.values)
                if announce is not None:
                    await announce(Hook.AFTER_CREATE, created)
            else:
                existing = await adapter.get(row.key)
                if existing is None:
                    plan.errors.append(
                        RowError(
                            row.line,
                            admin.spec.primary_key[0],
                            "No row with this key to update.",
                            str(row.key[0]),
                        )
                    )
                    continue
                if announce is not None:
                    await announce(Hook.BEFORE_UPDATE, existing)
                await adapter.update(existing, row.values)
                if announce is not None:
                    await announce(Hook.AFTER_UPDATE, existing)
        except (ValidationError, AdapterError) as exc:
            plan.errors.append(RowError(row.line, admin.title, str(exc)))
            continue
        written += 1
    return written


async def _export_rows(
    fort: FastFort,
    entry: Any,
    admin: ModelAdmin,
    query: ListQuery,
    columns: tuple[str, ...],
    limit: int,
) -> list[list[Any]]:
    """Every matching row, read a page at a time.

    Collected rather than yielded lazily because the session that produced them
    closes with its unit of work, and a generator handed to the response would
    still be reading from it after the request had let it go. Bounded by `limit`,
    which is what makes holding them defensible.
    """
    collected: list[list[Any]] = []

    async with fort.backend.unit_of_work() as uow:
        adapter = fort.backend.adapter(
            entry.model,
            uow,
            key=admin.spec.key,
            search_fields=admin.searchable(),
            select_related=tuple(admin.select_related),
            prefetch_related=tuple(admin.prefetch_related),
        )
        # Always from the first page. `query` carries whatever `?p=` the list
        # was on, and honouring it made an export started from page two skip
        # everything before it -- a silently short file, which is the worst kind.
        page = 1
        while len(collected) < limit:
            result = await adapter.list(
                ListQuery(
                    search=query.search,
                    filters=query.filters,
                    ordering=query.ordering,
                    page=page,
                    page_size=query.page_size,
                )
            )
            if not result.items:
                break
            for obj in result.items:
                # `export_cell`, not `cell`: a list summarises a geometry and a
                # file has to carry one an importer can read back.
                collected.append([admin.export_cell(obj, name) for name in columns])
                if len(collected) >= limit:
                    break
            page += 1

    return collected


def _page_size_choices(admin_settings: Any, active: int) -> list[int]:
    """The sizes the control offers, always including the one in force.

    A menu that cannot express the current state is a menu that looks broken:
    without this, a project configured to 25 rows would open a size control whose
    every option is wrong.
    """
    offered = {
        size for size in admin_settings.page_size_choices if size <= admin_settings.max_page_size
    }
    offered.add(min(active, admin_settings.max_page_size))
    return sorted(offered)


def _page_links(page_result: Any, page_url: Any) -> list[dict[str, Any]]:
    """Numbered pages with gaps, rather than only Previous and Next.

    Reaching page 12 by pressing Next eleven times is not navigation. The window
    is the ends plus the neighbours of the current page, so the control stays the
    same width whether there are four pages or four hundred.
    """
    total = page_result.pages
    current = page_result.page
    if total <= 1:
        return []

    wanted = {1, total, current, current - 1, current + 1}
    if current <= 3:
        wanted |= {2, 3}
    if current >= total - 2:
        wanted |= {total - 1, total - 2}

    numbers = sorted(number for number in wanted if 1 <= number <= total)
    links: list[dict[str, Any]] = []
    previous = 0
    for number in numbers:
        if previous and number - previous > 1:
            links.append({"gap": True})
        links.append(
            {"gap": False, "number": number, "url": page_url(number), "current": number == current}
        )
        previous = number
    return links


async def _selected_relation_options(
    adapter: Any, name: str, chosen: frozenset[str]
) -> tuple[tuple[str, str], ...]:
    """The options a searching relation filter starts with: the active ones.

    Looked up by term rather than by key because that is the only lookup the
    adapter protocol offers; a miss falls back to showing the raw value, which
    is still better than showing nothing.
    """
    if not chosen:
        return ()
    labels: dict[str, str] = {}
    try:
        found = await adapter.related_choices(name, "", limit=200)
    except (ValidationError, AdapterError):
        found = []
    for choice in found:
        labels[str(choice.value)] = choice.label or str(choice.value)
    return tuple((value, labels.get(value, value)) for value in sorted(chosen))
