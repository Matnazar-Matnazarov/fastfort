"""Two-step sign-in: a password, then a code from an authenticator app.

Every test drives the real forms through the ASGI stack, so the gate, CSRF, the
lockout and the cookies are the production ones. The property under test is
always the same from a different side: without a current code there is no
session -- not from the sign-in form, not from a replayed code, not from a
stale half-finished sign-in, and not from the token API.
"""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, sign_in
from tests.orm.models import StaffUser

from fastfort import FastFort, FastFortSettings
from fastfort.admin.security import PENDING_COOKIE
from fastfort.auth import totp
from fastfort.orm.sqlalchemy import SQLAlchemyBackend

SECRET = "n7Qw2xLp9vRt4KjM8sYzB3cF6hVdA1gE"
KEY = totp.new_secret()

pytestmark = pytest.mark.usefixtures("staff_user")


def build(backend: SQLAlchemyBackend, **auth: Any) -> FastAPI:
    fort = FastFort(
        FastFortSettings(  # type: ignore[call-arg]
            secret_key=SECRET,
            auth=auth,  # type: ignore[arg-type]
            security={"cookie_secure": False},  # type: ignore[arg-type]
            rate_limit={"enabled": False},  # type: ignore[arg-type]
        ),
        backend=backend,
    )
    fort.set_user_model(StaffUser)
    app = FastAPI()
    fort.mount(app)
    return app


@pytest.fixture
async def enrolled(
    session_factory: async_sessionmaker[AsyncSession], staff_user: StaffUser
) -> None:
    async with session_factory() as session:
        await session.execute(update(StaffUser).values(totp_secret=KEY))
        await session.commit()


@pytest.fixture
async def client(backend: SQLAlchemyBackend) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build(backend)), base_url="http://testserver"
    ) as opened:
        yield opened


def token_of(body: str) -> str:
    match = re.search(r'name="_csrf" value="([^"]+)"', body)
    assert match, body[:400]
    return match.group(1)


async def password_step(client: httpx.AsyncClient) -> httpx.Response:
    body = (await client.get("/admin/login")).text
    return await client.post(
        "/admin/login",
        data={
            "identity": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "_csrf": token_of(body),
            "next": "/admin/",
        },
    )


async def code_step(client: httpx.AsyncClient, code: str) -> httpx.Response:
    body = (await client.get("/admin/login/verify")).text
    return await client.post(
        "/admin/login/verify", data={"code": code, "_csrf": token_of(body), "next": "/admin/"}
    )


def current_code(offset: int = 0) -> str:
    return totp.code_at(KEY, int(time.time() // totp.PERIOD) + offset)


async def test_without_a_secret_nothing_changes(client: httpx.AsyncClient) -> None:
    """An account that never enrolled signs in with its password, as before."""
    response = await password_step(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/"


@pytest.mark.usefixtures("enrolled")
async def test_a_password_alone_is_not_a_session(client: httpx.AsyncClient) -> None:
    response = await password_step(client)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/login/verify")
    assert PENDING_COOKIE in response.cookies

    # Nothing behind the gate opens yet.
    assert (await client.get("/admin/")).status_code in {302, 303, 307}


@pytest.mark.usefixtures("enrolled")
async def test_the_code_completes_the_sign_in(client: httpx.AsyncClient) -> None:
    await password_step(client)
    page = await client.get("/admin/login/verify")
    assert 'autocomplete="one-time-code"' in page.text

    response = await code_step(client, current_code())
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/"
    assert (await client.get("/admin/")).status_code == 200


@pytest.mark.usefixtures("enrolled")
async def test_a_wrong_code_is_refused(client: httpx.AsyncClient) -> None:
    await password_step(client)
    wrong = "000000" if current_code() != "000000" else "111111"
    response = await code_step(client, wrong)
    assert response.status_code == 200
    assert "That code is not right" in response.text
    assert (await client.get("/admin/")).status_code in {302, 303, 307}


@pytest.mark.usefixtures("enrolled")
async def test_a_code_cannot_be_used_twice(backend: SQLAlchemyBackend) -> None:
    """A code read over a shoulder is worthless once its owner has used it."""
    app = build(backend)
    transport = httpx.ASGITransport(app=app)
    code = current_code()
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as owner:
        await password_step(owner)
        assert (await code_step(owner, code)).status_code == 303
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as thief:
        await password_step(thief)
        response = await code_step(thief, code)
        assert response.status_code == 200
        assert (await thief.get("/admin/")).status_code in {302, 303, 307}


@pytest.mark.usefixtures("enrolled")
async def test_the_code_page_needs_the_password_first(client: httpx.AsyncClient) -> None:
    assert (await client.get("/admin/login/verify")).status_code == 303
    body = (await client.get("/admin/login")).text
    response = await client.post(
        "/admin/login/verify",
        data={"code": current_code(), "_csrf": token_of(body), "next": "/admin/"},
    )
    assert "expired" in response.text
    assert (await client.get("/admin/")).status_code in {302, 303, 307}


@pytest.mark.usefixtures("enrolled")
async def test_a_forged_pending_cookie_is_refused(client: httpx.AsyncClient) -> None:
    client.cookies.set(PENDING_COOKIE, "eyJ1aWQiOiIxIn0.forged.signature")
    body = (await client.get("/admin/login/verify")).text
    response = await client.post(
        "/admin/login/verify",
        data={"code": current_code(), "_csrf": token_of(body), "next": "/admin/"},
    )
    assert "expired" in response.text
    assert (await client.get("/admin/")).status_code in {302, 303, 307}


@pytest.mark.usefixtures("enrolled")
async def test_wrong_codes_lock_the_account_out(backend: SQLAlchemyBackend) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build(backend, lockout_threshold=3)),
        base_url="http://testserver",
    ) as client:
        await password_step(client)
        wrong = "000000" if current_code() != "000000" else "111111"
        for _ in range(3):
            await code_step(client, wrong)
        response = await code_step(client, current_code())
        assert "Too many failed attempts" in response.text
        assert (await client.get("/admin/")).status_code in {302, 303, 307}


@pytest.mark.usefixtures("enrolled")
async def test_the_token_api_wants_the_code_too(backend: SQLAlchemyBackend) -> None:
    """Otherwise the second factor is optional for anyone who asks for a token."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build(backend, api_enabled=True)),
        base_url="http://testserver",
    ) as client:
        refused = await client.post(
            "/auth/token", data={"identity": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        assert refused.status_code == 401

        granted = await client.post(
            "/auth/token",
            data={"identity": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "otp": current_code()},
        )
        assert granted.status_code == 200, granted.text
        assert granted.json()["access_token"]


async def test_enrolling_from_the_account_page(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await sign_in(client)
    page = (await client.get("/admin/account")).text
    assert "Set up two-step verification" in page

    started = await client.post("/admin/account/two-factor/start", data={"_csrf": token_of(page)})
    assert started.status_code == 303

    page = (await client.get("/admin/account")).text
    assert "<svg" in page
    shown = re.search(r'<code class="ff-totp__secret">([A-Z2-7 ]+)</code>', page)
    assert shown
    secret = shown.group(1).replace(" ", "")

    # Nothing is stored until a code proves the phone has the key.
    async with session_factory() as session:
        assert (await session.get(StaffUser, 1)).totp_secret is None  # type: ignore[union-attr]

    wrong = await client.post(
        "/admin/account/two-factor/confirm", data={"_csrf": token_of(page), "code": "000000"}
    )
    if totp.verify(secret, "000000") is None:
        assert wrong.status_code == 400

    code = totp.code_at(secret, int(time.time() // totp.PERIOD))
    confirmed = await client.post(
        "/admin/account/two-factor/confirm", data={"_csrf": token_of(page), "code": code}
    )
    assert confirmed.status_code == 303

    async with session_factory() as session:
        assert (await session.get(StaffUser, 1)).totp_secret == secret  # type: ignore[union-attr]


@pytest.mark.usefixtures("enrolled")
async def test_turning_it_off_needs_the_password(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await password_step(client)
    await code_step(client, current_code())
    page = (await client.get("/admin/account")).text
    assert "Turn off two-step verification" in page

    await client.post(
        "/admin/account/two-factor/disable",
        data={"_csrf": token_of(page), "current_password": "wrong"},
    )
    async with session_factory() as session:
        assert (await session.get(StaffUser, 1)).totp_secret == KEY  # type: ignore[union-attr]

    await client.post(
        "/admin/account/two-factor/disable",
        data={"_csrf": token_of(page), "current_password": ADMIN_PASSWORD},
    )
    async with session_factory() as session:
        assert (await session.get(StaffUser, 1)).totp_secret is None  # type: ignore[union-attr]


async def test_a_demo_cannot_enrol_its_shared_account(
    backend: SQLAlchemyBackend, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Visitors to a public demo must not lock each other out of it."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build(backend, allow_password_change=False)),
        base_url="http://testserver",
    ) as client:
        await sign_in(client)
        page = (await client.get("/admin/account")).text
        assert "Set up two-step verification" not in page
        await client.post("/admin/account/two-factor/start", data={"_csrf": token_of(page)})
        assert "ff-totp__secret" not in (await client.get("/admin/account")).text
