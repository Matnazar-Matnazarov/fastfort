"""Changing your own password from `/account`.

The page that did not exist: an administrator could set anybody's password but
their own, short of editing their own row like a stranger's -- which a project
that never registered its user model could not do at all.

Each property is checked from the request a browser would send, signed in
through the real form, so the gate, the CSRF check and the session stamp are
the real ones.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import ADMIN_PASSWORD, sign_in
from tests.orm.models import StaffUser

from fastfort import FastFort, FastFortSettings
from fastfort.auth import verify_password
from fastfort.orm.sqlalchemy import SQLAlchemyBackend

SECRET = "n7Qw2xLp9vRt4KjM8sYzB3cF6hVdA1gE"
NEW = "a-brand-new-long-passphrase"

pytestmark = pytest.mark.usefixtures("staff_user")


def build(backend: SQLAlchemyBackend, **auth: Any) -> FastAPI:
    fort = FastFort(
        FastFortSettings(  # type: ignore[call-arg]
            secret_key=SECRET,
            auth=auth,  # type: ignore[arg-type]
            security={"cookie_secure": False},  # type: ignore[arg-type]
        ),
        backend=backend,
    )
    # Deliberately not registered: the page must work for a project whose user
    # model has no admin of its own, which is the case it exists for.
    fort.set_user_model(StaffUser)
    app = FastAPI()
    fort.mount(app)
    return app


@asynccontextmanager
async def signed_in(backend: SQLAlchemyBackend, **auth: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build(backend, **auth)), base_url="http://testserver"
    ) as client:
        await sign_in(client)
        yield client


async def change(
    client: httpx.AsyncClient, *, current: str, new: str, confirm: str | None = None
) -> httpx.Response:
    body = (await client.get("/admin/account")).text
    token = re.search(r'name="_csrf" value="([^"]+)"', body)
    assert token, body[:400]
    return await client.post(
        "/admin/account/password",
        data={
            "_csrf": token.group(1),
            "current_password": current,
            "new_password": new,
            "confirm_password": new if confirm is None else confirm,
        },
    )


async def stored_hash(factory: async_sessionmaker[AsyncSession]) -> str:
    async with factory() as session:
        user = (await session.execute(StaffUser.__table__.select())).first()
        assert user is not None
        return str(user.hashed_password)


async def test_the_account_page_is_reachable_from_the_menu(backend: SQLAlchemyBackend) -> None:
    async with signed_in(backend) as client:
        dashboard = (await client.get("/admin/")).text
        assert 'href="/admin/account"' in dashboard

        page = await client.get("/admin/account")
        assert page.status_code == 200
        assert 'name="current_password"' in page.text
        assert "admin@example.com" in page.text


async def test_the_account_page_is_behind_the_gate(backend: SQLAlchemyBackend) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build(backend)), base_url="http://testserver"
    ) as client:
        response = await client.get("/admin/account")
        assert response.status_code in {302, 303, 307}
        assert "/admin/login" in response.headers["location"]

        posted = await client.post("/admin/account/password", data={"new_password": NEW})
        assert posted.status_code in {302, 303, 307}


async def test_a_change_stores_the_new_password_and_keeps_this_session(
    backend: SQLAlchemyBackend, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with signed_in(backend) as client:
        response = await change(client, current=ADMIN_PASSWORD, new=NEW)
        assert response.status_code == 303

        assert verify_password(NEW, await stored_hash(session_factory))
        # The stamp moved, which signs out every cookie issued before -- but the
        # response carried a fresh one, so the person who changed it is still in.
        followed = await client.get("/admin/account")
        assert followed.status_code == 200
        assert "Your password has been changed." in followed.text


async def test_a_change_signs_out_every_other_session(backend: SQLAlchemyBackend) -> None:
    app = build(backend)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as mine,
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as elsewhere,
    ):
        await sign_in(mine)
        await sign_in(elsewhere)
        assert (await elsewhere.get("/admin/account")).status_code == 200

        assert (await change(mine, current=ADMIN_PASSWORD, new=NEW)).status_code == 303

        assert (await elsewhere.get("/admin/account")).status_code in {302, 303, 307}
        assert (await mine.get("/admin/account")).status_code == 200


async def test_the_current_password_is_required(
    backend: SQLAlchemyBackend, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """An open session on a shared screen must not be enough to keep the account."""
    before = await stored_hash(session_factory)
    async with signed_in(backend) as client:
        response = await change(client, current="not-the-password", new=NEW)
        assert response.status_code == 400
        assert "That is not your current password." in response.text
    assert await stored_hash(session_factory) == before


@pytest.mark.parametrize(
    ("new", "confirm", "message"),
    [
        (NEW, NEW + "x", "The two new passwords do not match."),
        ("short", None, "Use at least"),
        (ADMIN_PASSWORD, None, "Choose a password you are not already using."),
    ],
)
async def test_a_weak_or_mistyped_password_is_refused(
    backend: SQLAlchemyBackend,
    session_factory: async_sessionmaker[AsyncSession],
    new: str,
    confirm: str | None,
    message: str,
) -> None:
    before = await stored_hash(session_factory)
    async with signed_in(backend) as client:
        response = await change(client, current=ADMIN_PASSWORD, new=new, confirm=confirm)
        assert response.status_code == 400
        assert message in response.text
    assert await stored_hash(session_factory) == before


async def test_a_change_without_a_csrf_token_is_refused(
    backend: SQLAlchemyBackend, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    before = await stored_hash(session_factory)
    async with signed_in(backend) as client:
        response = await client.post(
            "/admin/account/password",
            data={
                "current_password": ADMIN_PASSWORD,
                "new_password": NEW,
                "confirm_password": NEW,
            },
        )
        assert response.status_code == 303
    assert await stored_hash(session_factory) == before


async def test_a_deployment_that_forbids_password_changes_forbids_this_one(
    backend: SQLAlchemyBackend, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """A public demo: the form is gone, and a hand-made POST changes nothing."""
    before = await stored_hash(session_factory)
    async with signed_in(backend, allow_password_change=False) as client:
        page = await client.get("/admin/account")
        assert 'name="current_password"' not in page.text
        assert "Passwords cannot be changed in this deployment." in page.text

        token = re.search(r'name="_csrf" value="([^"]+)"', page.text)
        assert token
        response = await client.post(
            "/admin/account/password",
            data={
                "_csrf": token.group(1),
                "current_password": ADMIN_PASSWORD,
                "new_password": NEW,
                "confirm_password": NEW,
            },
        )
        assert response.status_code == 303
    assert await stored_hash(session_factory) == before
