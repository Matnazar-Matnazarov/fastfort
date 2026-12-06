"""The `FastFort` object: configuration, registry and mounting.

There is one way to set FastFort up. A shorter "convenience" constructor would
double the number of code paths that have to stay correct, so the terse form
lives in `fastfort init`, which writes a working project, rather than in a second
signature here.
"""

from __future__ import annotations

import importlib
import importlib.util
import pkgutil
from types import ModuleType
from typing import TYPE_CHECKING, Any

from fastfort.auth.user_config import UserModelConfig

from .exceptions import ConfigurationError, ImproperlyConfigured, RegistrationError
from .hooks import HookRegistry
from .registry import AdminRegistry, RegistryEntry, default_model_key
from .settings import FastFortSettings

if TYPE_CHECKING:
    from fastapi import FastAPI

    from fastfort.orm.base import Backend

__all__ = ["FastFort"]


class FastFort:
    """A configured FastFort installation, ready to be mounted onto an app."""

    def __init__(
        self,
        settings: FastFortSettings,
        *,
        backend: Backend | None = None,
    ) -> None:
        self.settings = settings
        self.registry: AdminRegistry[Any] = AdminRegistry()
        self.hooks = HookRegistry()
        self._backend = backend
        self._teach_backend_the_registry()
        self._user_config: UserModelConfig | None = None
        self._mounted_on: FastAPI | None = None
        #: `None` means the per-process default; see `set_rate_limit_store`.
        self._rate_limit_store: Any = None
        #: The JWT service and what it is built from; see `configure_tokens`.
        self._tokens: Any = None
        self._refresh_token_store: Any = None
        self._token_signing_key: str | None = None
        self._token_verifying_key: str | None = None
        #: Set by the admin router when it is built. Exposed so a project can
        #: reach `fort.auth.set_password(user, ...)` from a CLI or a seed script.
        self.auth: Any = None
        #: `None` means the default layout; see the `dashboard` property.
        self._dashboard: Any = None
        #: Set by `record_sign_ins`. Kept so a project can reach the recorder
        #: again -- an API that signs people in writes its own rows through it.
        self._sign_in_recorder: Any = None
        self._api_tokens: Any = None
        #: Set by `enable_favorites`. `None` means no star is drawn anywhere.
        self._favorites: Any = None
        #: Set by `enable_notifications`. `None` means no bell, and no query
        #: for one on any page.
        self._notifications: Any = None
        #: Set by `enable_audit_log`. `None` means no History link and no
        #: Activity page.
        self._audit_log: Any = None

    def __repr__(self) -> str:
        state = "mounted" if self._mounted_on is not None else "not mounted"
        return f"<FastFort {self.settings.project_name!r}: {len(self.registry)} model(s), {state}>"

    # -- wiring -------------------------------------------------------------

    @property
    def backend(self) -> Backend:
        if self._backend is None:
            raise ImproperlyConfigured(
                "No ORM backend is configured.",
                hint=(
                    "Pass one when constructing FastFort, for example: "
                    "FastFort(settings, backend=SQLAlchemyBackend(session_factory=..., base=Base))."
                ),
            )
        return self._backend

    @property
    def tokens(self) -> Any:
        """The JWT service, built on first use.

        Lazily, because most projects never touch it and building it validates
        the algorithm against the keys it was given -- a check that should fire
        for someone using tokens and not for someone who only wanted an admin.
        """
        if self._tokens is None:
            from fastfort.auth.tokens import TokenService

            self._tokens = TokenService(
                self.settings,
                store=self._refresh_token_store,
                signing_key=self._token_signing_key,
                verifying_key=self._token_verifying_key,
                account_stamp=self._account_stamp if self.has_user_model else None,
            )
        return self._tokens

    async def _account_stamp(self, subject: str) -> str | None:
        """The password stamp of an active account, or `None`.

        What a refresh is checked against: a deleted or deactivated account
        gets `None`, and a changed password a different stamp. The digest is
        the browser session's, so changing a password ends both kinds of
        session at once.
        """
        # `fort.auth` exists from `mount()` on; a token service used before then
        # -- a script, a test, a worker that never mounts -- builds its own.
        auth = self.auth
        if auth is None:
            from fastfort.auth.service import AdminAuth

            auth = AdminAuth(self)
        user = await auth._get_user(subject)
        config = self.user_config
        if user is None or not config.is_active(user):
            return None
        stamp: str = auth.sessions.stamp_for(config.password_hash_of(user))
        return stamp

    def configure_tokens(
        self,
        *,
        store: Any | None = None,
        signing_key: str | None = None,
        verifying_key: str | None = None,
    ) -> None:
        """Point the JWT service at a shared store, or at an asymmetric key pair.

        The default refresh store is per-process, which is right for one worker
        and wrong for several: two workers each holding half the families means a
        token spent on one is still live on the other, and the replay detection
        that rotation exists for quietly stops working.

        `signing_key` and `verifying_key` are for `RS256` and `EdDSA`, where the
        point is that another service can verify a token this one minted without
        being able to mint one. With `HS256` neither is needed -- the secret key
        does both jobs.

        Call before the first use of `fort.tokens`; afterwards the service is
        already built and would silently keep what it had.
        """
        if self._tokens is not None:
            raise ConfigurationError(
                "The token service has already been built.",
                hint="Call configure_tokens() before the first use of fort.tokens.",
            )
        self._refresh_token_store = store
        self._token_signing_key = signing_key
        self._token_verifying_key = verifying_key

    def set_backend(self, backend: Backend) -> None:
        if self._mounted_on is not None:
            raise ConfigurationError(
                "The backend cannot be changed after mount().",
                hint="Configure FastFort fully before calling mount().",
            )
        self._backend = backend
        self._teach_backend_the_registry()

    def _teach_backend_the_registry(self) -> None:
        """Let the backend name a relation's target by its *registered* key.

        Introspection derives a key from the model's module by default, so a
        `Product.category` pointing at a model registered as `shop.category`
        came back as `test_api.category` -- a key nothing could look up. Every
        feature that resolves a relation to the admin behind it was therefore
        quietly doing nothing: the autocomplete fell back to guessing which
        columns to search, and the buttons beside a foreign key never appeared.

        Resolved through the registry when the target is registered, and by the
        backend's own rule when it is not, because pointing at a model that has
        no admin page of its own is perfectly normal.
        """
        backend = self._backend
        setter = getattr(backend, "set_key_resolver", None)
        if setter is None:
            return

        def resolve(model: type) -> str:
            entry = self.registry.get(model)
            return entry.key if entry is not None else default_model_key(model)

        setter(resolve)

    @property
    def user_config(self) -> UserModelConfig:
        if self._user_config is None:
            raise ImproperlyConfigured(
                "No user model has been configured.",
                hint="Call fort.set_user_model(User) before mount().",
            )
        return self._user_config

    @property
    def has_user_model(self) -> bool:
        return self._user_config is not None

    def set_user_model(self, model: type, **fields: str) -> UserModelConfig:
        """Tell FastFort which class represents a user.

        Field names that match the usual conventions are detected; anything named
        differently is passed explicitly::

            fort.set_user_model(User, identity_field="login", password_field="pwd")
        """
        # The attribute names come from the backend rather than from the class.
        # SQLAlchemy puts a descriptor on the class for every column and
        # Tortoise does not -- its fields live only in `Model._meta` -- so
        # `hasattr(User, "email")` is False for a Tortoise model that plainly
        # has an email, and detection guessed nothing at all.
        # A backend is optional until `mount`, so a project that sets its user
        # model first still works -- it simply falls back to `hasattr`.
        known: frozenset[str] | None = None
        backend = self._backend
        if backend is not None:
            try:
                spec = backend.introspect(model, key="fastfort.user")
            except Exception:
                # Any backend that cannot describe this class -- one that does
                # not own it, or a stand-in that implements only part of the
                # protocol -- leaves detection on its `hasattr` fallback. A
                # user model is named at configuration time, and failing there
                # over a lookup that is only an optimisation would turn a
                # working setup into a start-up error.
                known = None
            else:
                known = frozenset(field.name for field in spec)

        self._user_config = UserModelConfig.detect(model, known, **fields)
        return self._user_config

    # -- sign-in records ----------------------------------------------------

    def record_sign_ins(
        self,
        model: type,
        *,
        failures: bool = True,
        locate: Any = None,
    ) -> Any:
        """Write a row for every sign-in -- who, from which address, on what::

            from fastfort.orm.sqlalchemy import SignInRecordMixin

            class SignInRecord(SignInRecordMixin, Base):
                __tablename__ = "admin_sign_in"

            fort.record_sign_ins(SignInRecord)

        The table is the project's, because FastFort ships no migrations. The
        mixin above declares every column it knows how to fill; a project that
        wants fewer declares fewer, and only `at`, `successful` and `address`
        are required.

        `failures=False` records only the successes. The default is to record
        both, because a log of successes says nothing about the night somebody
        tried four hundred passwords.

        `locate` turns an address into a place, for a project that has a GeoIP
        database. FastFort bundles none and calls no service: one would be a
        hundred megabytes going stale inside a wheel, and the other would hand
        every administrator's address to a third party from inside the login
        handler.

        Returns the recorder, so a project can write its own rows -- a sign-in
        through an API, say -- with `await recorder.write(record)`.
        """
        from fastfort.auth.signins import SignInRecorder

        recorder = SignInRecorder(self, model, failures=failures, locate=locate)
        recorder.check()
        recorder.attach()
        self._sign_in_recorder = recorder
        return recorder

    def enable_api_tokens(self, model: type) -> Any:
        """Long-lived personal access tokens, against a table the project owns::

            from fastfort.orm.sqlalchemy import ApiTokenMixin

            class ApiToken(ApiTokenMixin, Base):
                __tablename__ = "admin_api_token"

            fort.enable_api_tokens(ApiToken)

        For the things that are not browsers: a cron job, a deployment script,
        a partner integration. `auth.api_enabled` issues JWTs from a password,
        which is right for a client with a person behind it and wrong for a
        machine that has no password to type and nobody awake to notice a
        failed refresh.

        The columns are checked here rather than on the first authenticated
        request, so a mistyped schema names itself at start-up.

        Returns the service, which is how a token is actually minted::

            issued = await fort.api_tokens.issue(user=user, name="deploy")
            print(issued.secret)  # the only time it is readable

        The secret is never stored -- only its SHA-256 digest and a short
        prefix. See `auth/api_tokens.py` for why that digest is not Argon2.
        """
        from fastfort.auth.api_tokens import ApiTokens

        tokens = ApiTokens(self, model)
        tokens.check()
        self._api_tokens = tokens
        return tokens

    @property
    def api_tokens(self) -> Any:
        """The token service, or `None` until `enable_api_tokens` is called."""
        return self._api_tokens

    def enable_favorites(self, model: type) -> Any:
        """Let people star rows, against a table the project owns::

            from fastfort.orm.sqlalchemy import FavoriteMixin

            class Favorite(FavoriteMixin, Base):
                __tablename__ = "admin_favorite"

            fort.enable_favorites(Favorite)

        A star appears on every list row and every change form, and the stars
        of every model collect on one page. It is per-account: what somebody
        stars is where they left off, not a property of the row.

        One table serves every registered model, which is why the target is
        named by a registry key and a primary key rather than by a foreign key
        -- see `auth/favorites.py` for why, and for what that costs.

        The columns are checked here rather than on the first click, so a
        mistyped schema names itself at start-up.
        """
        from fastfort.auth.favorites import Favorites

        favorites = Favorites(self, model)
        favorites.check()
        favorites.attach()
        self._favorites = favorites
        return favorites

    @property
    def favorites(self) -> Any:
        """The favorites service, or `None` until `enable_favorites` is called."""
        return self._favorites

    def enable_notifications(self, model: type) -> Any:
        """Put a bell in the top bar, backed by a table the project owns::

            from fastfort.orm.sqlalchemy import NotificationMixin

            class Notification(NotificationMixin, Base):
                __tablename__ = "admin_notification"

            fort.enable_notifications(Notification)

        Then send from anywhere with `await fort.notify(...)`. The bell shows
        the unread count and the newest few; opening one marks it read and
        follows its link. It costs one query per admin page -- see
        `auth/notifications.py`.
        """
        from fastfort.auth.notifications import Notifications

        notifications = Notifications(self, model)
        notifications.check()
        self._notifications = notifications
        return notifications

    @property
    def notifications(self) -> Any:
        """The notifications service, or `None` until `enable_notifications`."""
        return self._notifications

    async def notify(
        self,
        to: Any,
        title: str,
        *,
        body: str = "",
        url: str = "",
        level: str = "info",
    ) -> int:
        """Ring the bell of one account, or of several::

            await fort.notify(user, "Export ready", url="/admin/exports/42")
            await fort.notify(admins, "Payment failed", level="error", body=reason)

        `to` is a user object, a primary key, or an iterable of either. The
        title is what the bell shows; `body` is for the notifications page.
        `level` is `info`, `success`, `warning` or `error`. Returns how many
        accounts were notified.
        """
        if self._notifications is None:
            raise ConfigurationError(
                "fort.notify() was called but notifications are not enabled.",
                hint="Call fort.enable_notifications(Notification) at start-up.",
            )
        sent: int = await self._notifications.send(to, title, body=body, url=url, level=level)
        return sent

    def enable_audit_log(self, model: type) -> Any:
        """Record every create, change and delete the admin makes::

            from fastfort.orm.sqlalchemy import AuditEntryMixin

            class AuditEntry(AuditEntryMixin, Base):
                __tablename__ = "admin_audit"

            fort.enable_audit_log(AuditEntry)

        Each entry names who, when, from which address, and for a change which
        fields went from what to what -- diffed before-against-after, so a form
        with twenty fields and one edit logs one change. Sensitive columns are
        never written. Every record gains a *History* page and the sidebar an
        *Activity* page.

        A listener on the CRUD hooks and nothing more -- see
        `contrib/audit.py` for what that means for writes made outside the
        admin, and why a failed write is logged rather than raised.
        """
        from fastfort.contrib.audit import AuditLog

        audit = AuditLog(self, model)
        audit.check()
        audit.attach()
        self._audit_log = audit
        return audit

    @property
    def audit_log(self) -> Any:
        """The audit log, or `None` until `enable_audit_log` is called."""
        return self._audit_log

    # -- dashboard ----------------------------------------------------------

    @property
    def dashboard(self) -> Any:
        """The dashboard's widgets, defaulting to the layout everyone starts with.

        Built on first read rather than in `__init__`, because the default names
        classes from `fastfort.admin` and importing those from here at
        construction time would be the admin layer reaching back into the core.
        """
        if self._dashboard is None:
            from fastfort.admin.dashboard import Dashboard

            self._dashboard = Dashboard()
        return self._dashboard

    def set_dashboard(self, *widgets: Any) -> None:
        """Replace what the dashboard shows, in the order given::

            from fastfort.admin import Counts, Metric, Recent, Trend

            fort.set_dashboard(
                Metric(Shipment, days=14),
                Trend(Shipment, days=30),
                Recent(Invoice),
                Counts(),
            )

        Calling it with nothing empties the dashboard down to the page header,
        which is a reasonable thing to want and a confusing thing to reach by
        accident -- so it is spelled `fort.set_dashboard()` and nothing else.

        Every widget is checked here rather than at render time. A dashboard is
        configured once at start-up and read on every request; a typo that
        raises on the first page load, in a stack that says nothing about which
        argument was wrong, is a bad trade for one isinstance call.
        """
        from fastfort.admin.dashboard import Dashboard, Widget

        for position, widget in enumerate(widgets):
            if not isinstance(widget, Widget):
                raise ConfigurationError(
                    f"Argument {position + 1} to set_dashboard() is a "
                    f"{type(widget).__name__}, which is not a dashboard widget.",
                    hint=(
                        "Pass instances of the widgets in fastfort.admin -- Counts(), "
                        "Metric(Model), Trend(Model), Breakdown(Model, 'status'), "
                        "Recent(Model) -- or of your own subclass of "
                        "fastfort.admin.dashboard.Widget."
                    ),
                )
        self._dashboard = Dashboard(widgets=widgets)

    # -- registration -------------------------------------------------------

    def register(self, model: type, admin: Any, *, key: str | None = None) -> RegistryEntry[Any]:
        """Register a model together with the admin object describing it."""
        return self.registry.register(model, admin, key=key)

    def _attach_pending(self) -> int:
        """Attach anything `@admin.register` buffered at import time.

        Drained rather than read, so importing the same module twice cannot
        register the same model twice.
        """
        from fastfort.admin.decorators import take_pending

        attached = 0
        for item in take_pending():
            self.registry.register(item.model, item.admin, key=item.key)
            attached += 1
        return attached

    def include_admin(self, *module_paths: str) -> tuple[ModuleType, ...]:
        """Import modules so their registration decorators run.

        The explicit counterpart to `autodiscover`: nothing is guessed, and an
        import error is reported against the module that was asked for rather
        than swallowed.
        """
        modules: list[ModuleType] = []
        for path in module_paths:
            try:
                modules.append(importlib.import_module(path))
            except ModuleNotFoundError as exc:
                # A missing dependency *inside* the module is a real error; only a
                # missing module of the requested name is a configuration mistake.
                if exc.name == path or (exc.name and path.startswith(f"{exc.name}.")):
                    raise RegistrationError(
                        f"Cannot import admin module {path!r}: it does not exist.",
                        hint="Check the dotted path, and that the package is importable.",
                    ) from exc
                raise
        self._attach_pending()
        return tuple(modules)

    def autodiscover(self, *packages: str, module_name: str = "admin") -> tuple[str, ...]:
        """Import every ``<package>/**/admin.py`` and return what was imported.

        Convenience, not magic: the return value names each module that was
        loaded, and ``fastfort check`` prints it, so what happened is always
        visible. Modules that raise during import are not suppressed.
        """
        discovered: list[str] = []

        for package_name in packages:
            try:
                package = importlib.import_module(package_name)
            except ModuleNotFoundError as exc:
                raise RegistrationError(
                    f"Cannot autodiscover in {package_name!r}: the package does not exist.",
                    hint="Pass the importable package name, for example fort.autodiscover('app').",
                ) from exc

            direct = f"{package_name}.{module_name}"
            if _module_exists(direct):
                importlib.import_module(direct)
                discovered.append(direct)

            for path in getattr(package, "__path__", ()):
                for info in pkgutil.walk_packages([path], prefix=f"{package_name}."):
                    if info.name.rsplit(".", 1)[-1] != module_name:
                        continue
                    importlib.import_module(info.name)
                    discovered.append(info.name)

        self._attach_pending()
        return tuple(dict.fromkeys(discovered))

    # -- diagnostics --------------------------------------------------------

    def check(self, *, deploy: bool = False) -> list[str]:
        """Return everything that looks wrong, most severe first.

        Collecting problems instead of raising on the first one means a single
        run tells you everything to fix.
        """
        issues: list[str] = []

        if self._backend is None:
            issues.append("No ORM backend is configured; pass one to FastFort(...).")
        if self._user_config is None:
            issues.append("No user model is configured; call fort.set_user_model(User).")

        if self._backend is not None:
            unsupported = [
                f"{entry.model.__name__} ({entry.key})"
                for entry in self.registry
                if not self._backend.supports(entry.model)
            ]
            if unsupported:
                issues.append(
                    f"The {self._backend.name} backend cannot handle: {', '.join(unsupported)}."
                )

        if not len(self.registry):
            issues.append(
                "No models are registered, so the admin will be empty. "
                "Did you forget fort.autodiscover(...) or fort.include_admin(...)?"
            )

        if deploy:
            issues.extend(self.settings.deployment_issues())

        return issues

    # -- mounting -----------------------------------------------------------

    def mount(self, app: FastAPI) -> None:
        """Attach the admin and auth routes to `app`.

        Called once, after everything is registered. Configuration problems that
        would only surface on a later request are raised here instead.
        """
        if self._mounted_on is not None:
            raise ConfigurationError(
                "This FastFort instance is already mounted.",
                hint="Create a separate FastFort instance per application.",
            )

        # A project that imported its admin modules directly, without going
        # through include_admin or autodiscover, still gets its registrations.
        self._attach_pending()

        # Accessing the properties raises with the actionable message.
        _ = self.backend
        _ = self.user_config

        blocking = [issue for issue in self.check() if "No models are registered" not in issue]
        if blocking:
            listed = "\n".join(f"  - {issue}" for issue in blocking)
            raise ImproperlyConfigured(f"FastFort cannot be mounted:\n{listed}")

        from fastfort.admin.security import LoginRequired, SecurityHeadersMiddleware
        from fastfort.admin.throttle import RateLimitMiddleware

        app.include_router(self._build_router(), prefix=self.settings.admin.url)

        # The token API, when a project asked for it. Included before the
        # middleware below so that its `/token` route is inside the prefix the
        # limiter covers -- an unmetered password endpoint would undo the point
        # of metering the admin's own.
        if self.settings.auth.api_enabled:
            from fastfort.auth.api import build_auth_router

            app.include_router(build_auth_router(self), prefix=self.settings.auth_url)

        # The gate raises; this turns it into the redirect. Registered on the app
        # because exception handlers are not a router-level concern in Starlette.
        async def _login_required(_: Any, exc: Exception) -> Any:
            assert isinstance(exc, LoginRequired)
            return exc.to_response()

        app.add_exception_handler(LoginRequired, _login_required)

        from fastfort.admin.errors import install_error_pages

        install_error_pages(app, self.settings)
        app.add_middleware(SecurityHeadersMiddleware, settings=self.settings)

        # Added last, so it runs first: Starlette applies middleware in reverse.
        # A refused request has to be refused before anything reads a session,
        # touches the database or hashes a password -- work done in front of the
        # limiter is work an attacker still gets for free.
        app.add_middleware(
            RateLimitMiddleware, settings=self.settings, store=self._rate_limit_store
        )

        self._mounted_on = app

    def set_rate_limit_store(self, store: Any) -> None:
        """Use `store` instead of the per-process default.

        The default keeps its buckets in memory, which is exactly right for one
        worker and wrong for four: four processes each holding a quarter of the
        counters means four times the allowance in practice. A project running
        more than one worker should back this with something they share -- Redis,
        typically -- and `fastfort check --deploy` says so rather than leaving it
        to be discovered under load.

        Call before `mount()`; afterwards the middleware already holds the one it
        was given.
        """
        if self._mounted_on is not None:
            raise ConfigurationError(
                "The rate limit store cannot be replaced after mount().",
                hint="Call set_rate_limit_store() before mount().",
            )
        self._rate_limit_store = store

    def _build_router(self) -> Any:
        """Build the admin router.

        Imported here rather than at module scope: `fastfort.admin` sits above
        `fastfort.core`, and a top-level import would invert the layering.
        """
        from fastfort.admin.site import build_admin_router

        return build_admin_router(self)


def _module_exists(dotted_path: str) -> bool:
    """Whether a module can be located without importing it."""
    try:
        return importlib.util.find_spec(dotted_path) is not None
    except (ImportError, AttributeError, ValueError):
        return False
