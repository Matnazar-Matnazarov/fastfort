"""Signing in and out of the admin.

The two rules that shape this module:

*Failures are indistinguishable.* Wrong password, unknown address, inactive
account, not a staff member -- all produce the same message and the same amount
of work. Telling them apart hands an attacker a user enumeration oracle for free.

*The cost is paid either way.* A password is verified even when no user was found,
against a fixed dummy hash, so response time does not reveal which addresses are
registered.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from itsdangerous import BadSignature, URLSafeTimedSerializer

from fastfort.core.exceptions import SecurityError
from fastfort.core.hooks import Hook
from fastfort.i18n import translatable
from fastfort.spec import Filter, FilterOperator, ListQuery

from . import totp
from .addresses import client_address
from .csrf import CsrfProtection
from .lockout import Lockout, LockoutStore
from .passwords import hash_password, needs_rehash, verify_password
from .sessions import SessionCodec

if TYPE_CHECKING:
    from starlette.requests import Request

    from fastfort.core.app import FastFort

__all__ = ["AdminAuth", "AuthResult"]

#: One message for every failure mode. Anything more specific is an oracle.
#:
#: Worded without naming the admin, because the same call now answers the token
#: endpoint as well, where `require_staff` is off and "an account that can use
#: the admin" would be describing a check that was not performed.
GENERIC_FAILURE = translatable("Those credentials do not match an account that can sign in here.")

#: The second step's one message. Unlike the first it may be specific: whoever
#: reads it has already proved the password, so there is no account to reveal.
WRONG_CODE = translatable("That code is not right. Check the time on your phone, and try again.")

#: How long a correct password stays good for while the code is typed. Long
#: enough to find a phone, short enough that a stolen half-finished sign-in is
#: worthless by the time anybody could use it.
PENDING_TTL = 300

#: Domain separation from the session cookie, which is signed with the same key:
#: a half-finished sign-in must never verify as a finished one.
_PENDING_SALT = "fastfort.admin.two-factor"


@dataclass(frozen=True, slots=True)
class AuthResult:
    """A successful sign-in."""

    user: Any
    session_cookie: str
    #: Set instead of `session_cookie` when the password was right and the
    #: account still owes a second factor: the signed value the code page
    #: carries forward. Never a session.
    pending: str = ""


class AdminAuth:
    """Authentication for the admin, built over whatever backend is configured."""

    def __init__(self, fort: FastFort, *, lockout_store: LockoutStore | None = None) -> None:
        self._fort = fort
        self.sessions = SessionCodec(fort.settings)
        self.csrf = CsrfProtection(fort.settings)
        self.lockout = Lockout(fort.settings.auth, lockout_store)
        self.used_codes = totp.UsedCodes()
        self._pending = URLSafeTimedSerializer(
            fort.settings.secret_key.get_secret_value(), salt=_PENDING_SALT
        )

    # -- signing in ---------------------------------------------------------

    async def authenticate(
        self,
        *,
        identity: str,
        password: str,
        address: str,
        request: Request | None = None,
        require_staff: bool = True,
        otp: str | None = None,
        allow_pending: bool = False,
    ) -> AuthResult:
        """Verify credentials, or raise `SecurityError` with a generic message.

        `require_staff` is what the admin means by a sign-in and is not what an
        API means by one. The admin is a staff tool, so the default stays as it
        was; the token endpoint in `api.py` passes `False` unless a project asks
        otherwise, because an ordinary customer authenticating against an API is
        not asking to be let into the admin and should not have to be staff to
        be told their password was right.

        An account with a TOTP secret owes a second factor. The admin passes
        `allow_pending` and gets a `pending` result to carry to the code page;
        the token API passes the `otp` it was sent, and without one the sign-in
        fails with the generic message -- an API that issued tokens on a
        password alone would make the second factor optional for anyone who
        knew to ask for a token instead.
        """
        state = await self.lockout.check(address=address, identity=identity)
        if state.locked:
            raise _locked(state.retry_after)

        user = await self._find_user(identity)
        config = self._fort.user_config

        # Verified unconditionally: skipping it when `user is None` is what turns
        # response time into a list of registered addresses.
        stored_hash = config.password_hash_of(user) if user is not None else ""
        correct = verify_password(password, stored_hash)

        allowed = (
            user is not None
            and correct
            and config.is_active(user)
            and (config.is_staff(user) or not require_staff)
        )
        if not allowed:
            await self.lockout.record_failure(address=address, identity=identity)
            await self._fort.hooks.emit(
                Hook.LOGIN_FAILED, request=request, identity=identity, reason="rejected"
            )
            raise SecurityError(GENERIC_FAILURE)

        # Raising the cost parameters should upgrade accounts as people sign in,
        # rather than never. Before the second factor, so the stamp a pending
        # sign-in carries is the one the finished session will match.
        if needs_rehash(stored_hash):
            await self._store_password_hash(user, hash_password(password))
            stored_hash = config.password_hash_of(user)

        secret = config.totp_secret_of(user)
        if secret:
            if otp is None and allow_pending:
                return AuthResult(
                    user=user,
                    session_cookie="",
                    pending=self._pending.dumps(
                        {
                            "uid": str(getattr(user, config.id_field)),
                            "st": self.sessions.stamp_for(stored_hash),
                        }
                    ),
                )
            if not self._accept_code(user, secret, otp or ""):
                await self.lockout.record_failure(address=address, identity=identity)
                await self._fort.hooks.emit(
                    Hook.LOGIN_FAILED, request=request, identity=identity, reason="second_factor"
                )
                raise SecurityError(GENERIC_FAILURE)

        await self.lockout.record_success(address=address, identity=identity)
        await self._fort.hooks.emit(Hook.USER_LOGGED_IN, request=request, user=user)
        return AuthResult(
            user=user,
            session_cookie=self.sessions.issue(
                user_id=getattr(user, config.id_field), password_hash=stored_hash
            ),
        )

    async def complete_second_factor(
        self, *, pending: str | None, code: str, address: str, request: Request | None = None
    ) -> AuthResult:
        """Finish a sign-in the password started, or raise `SecurityError`.

        The pending value proves the password was right within the last five
        minutes; it is re-checked against the account's current password stamp,
        so a password changed in between voids it. Wrong codes count against
        the same lockout as wrong passwords, keyed on the account, because six
        digits are a million guesses and a lockout is what makes that a lot.
        """
        try:
            payload = self._pending.loads(pending or "", max_age=PENDING_TTL)
        except (BadSignature, Exception):
            payload = None
        if not isinstance(payload, dict) or not isinstance(payload.get("uid"), str):
            raise SecurityError(
                translatable("Your sign-in expired before the code arrived."),
                hint=translatable("Sign in again with your password."),
            )

        config = self._fort.user_config
        user = await self._get_user(payload["uid"])
        if (
            user is None
            or not config.is_active(user)
            or not config.is_staff(user)
            or not self.sessions.matches(
                self.sessions.read_stamp(payload.get("st")), config.password_hash_of(user)
            )
        ):
            raise SecurityError(
                translatable("Your sign-in expired before the code arrived."),
                hint=translatable("Sign in again with your password."),
            )

        identity = config.identity_of(user)
        state = await self.lockout.check(address=address, identity=identity)
        if state.locked:
            raise _locked(state.retry_after)

        if not self._accept_code(user, config.totp_secret_of(user), code):
            await self.lockout.record_failure(address=address, identity=identity)
            await self._fort.hooks.emit(
                Hook.LOGIN_FAILED, request=request, identity=identity, reason="second_factor"
            )
            raise SecurityError(WRONG_CODE)

        await self.lockout.record_success(address=address, identity=identity)
        await self._fort.hooks.emit(Hook.USER_LOGGED_IN, request=request, user=user)
        return AuthResult(
            user=user,
            session_cookie=self.sessions.issue(
                user_id=getattr(user, config.id_field),
                password_hash=config.password_hash_of(user),
            ),
        )

    def _accept_code(self, user: Any, secret: str, code: str) -> bool:
        """Whether `code` is current for `secret` and has not been used before."""
        counter = totp.verify(secret, code)
        if counter is None:
            return False
        account = str(getattr(user, self._fort.user_config.id_field))
        return self.used_codes.accept(account, counter)

    async def set_totp_secret(self, user: Any, secret: str | None) -> None:
        """Store (or, with None, clear) an account's second factor."""
        config = self._fort.user_config
        async with self._fort.backend.unit_of_work() as uow:
            adapter = self._fort.backend.adapter(config.model, uow, key="fastfort.user")
            merged = await adapter.get((getattr(user, config.id_field),))
            if merged is not None:
                setattr(merged, config.totp_field, secret)
        setattr(user, config.totp_field, secret)

    # -- reading the current user -------------------------------------------

    async def current_user(self, request: Request) -> Any | None:
        """The signed-in user, or None.

        Returns None for a tampered, expired or stale cookie alike: the response
        in every case is the login page.
        """
        session = self.sessions.read(request.cookies.get(self._fort.settings.security.cookie_name))
        if session is None:
            return None

        user = await self._get_user(session.user_id)
        if user is None:
            return None

        config = self._fort.user_config
        if not (config.is_active(user) and config.is_staff(user)):
            return None

        # The stamp is what makes a password change log every device out.
        if not self.sessions.matches(session, config.password_hash_of(user)):
            return None

        return user

    async def set_password(self, user: Any, password: str) -> None:
        """Store a new password hash, invalidating every existing session."""
        await self._store_password_hash(user, hash_password(password))
        await self._fort.hooks.emit(Hook.PASSWORD_CHANGED, request=None, user=user)

    # -- request helpers ----------------------------------------------------

    def client_address(self, request: Request) -> str:
        """The address to lock out against.

        `X-Forwarded-For` is only read when the deployment says a proxy sets it,
        and then it is counted from the *right*. This used to take the leftmost
        entry, which is the conventional reading and the wrong one: the header
        arrives with the request, so the left is what the sender wrote and each
        proxy appends to the right of it. `X-Forwarded-For: 1.2.3.4` on every
        attempt therefore bought a fresh lockout counter every time, which is the
        whole of the defence this address is used for.

        Shared with the rate limiter deliberately -- two answers to "who is this"
        is one of them being wrong.
        """
        return client_address(
            request.scope, forwarded_depth=self._fort.settings.security.effective_forwarded_depth
        )

    # -- storage ------------------------------------------------------------

    async def _find_user(self, identity: str) -> Any | None:
        """Look a user up by the configured identity field."""
        config = self._fort.user_config
        cleaned = identity.strip()
        if not cleaned:
            return None

        async with self._fort.backend.unit_of_work() as uow:
            adapter = self._fort.backend.adapter(config.model, uow, key="fastfort.user")
            page = await adapter.list(
                ListQuery(
                    filters=(Filter(config.identity_field, FilterOperator.IEXACT, cleaned),),
                    page_size=2,
                )
            )
        # Exactly one match, or nothing. Two would mean the identity column is not
        # unique, which is a data problem we must not resolve by guessing.
        return page.items[0] if len(page.items) == 1 else None

    async def _get_user(self, user_id: str) -> Any | None:
        config = self._fort.user_config
        async with self._fort.backend.unit_of_work() as uow:
            adapter = self._fort.backend.adapter(config.model, uow, key="fastfort.user")
            spec = adapter.spec
            try:
                coerced = _coerce_key(user_id, spec.field(config.id_field))
            except KeyError:
                return None
            return await adapter.get((coerced,))

    async def _store_password_hash(self, user: Any, hashed: str) -> None:
        config = self._fort.user_config
        async with self._fort.backend.unit_of_work() as uow:
            adapter = self._fort.backend.adapter(config.model, uow, key="fastfort.user")
            merged = await adapter.get((getattr(user, config.id_field),))
            if merged is not None:
                setattr(merged, config.password_field, hashed)
        setattr(user, config.password_field, hashed)


def _locked(retry_after: int) -> SecurityError:
    return SecurityError(
        translatable("Too many failed attempts. Try again shortly."),
        hint=translatable("Wait about {seconds} seconds before trying again."),
        placeholders={"seconds": retry_after},
    )


def _coerce_key(raw: str, field: Any) -> Any:
    """Turn a cookie's string user id back into the column's type."""
    from fastfort.spec import FieldType

    if field.type in {FieldType.INTEGER, FieldType.BIGINT}:
        try:
            return int(raw)
        except ValueError:
            return raw
    if field.type is FieldType.UUID:
        import uuid

        try:
            return uuid.UUID(raw)
        except ValueError:
            return raw
    return raw
