"""The bell: `fort.notify()` from application code, and what the admin does with it.

Driven through the real stack, signed in through the real form, so the gate
and CSRF are the production ones. What matters most here is ownership: a
notification is one person's, and nobody else can read it, open it or clear
it -- not even by guessing its id.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import sign_in
from tests.orm.models import Notification, Product, StaffUser

from fastfort import FastFort, FastFortSettings, admin
from fastfort.core.exceptions import ConfigurationError
from fastfort.orm.sqlalchemy import SQLAlchemyBackend

SECRET = "n7Qw2xLp9vRt4KjM8sYzB3cF6hVdA1gE"

pytestmark = pytest.mark.usefixtures("staff_user")


def make_fort(backend: SQLAlchemyBackend, *, enabled: bool = True) -> FastFort:
    fort = FastFort(
        FastFortSettings(  # type: ignore[call-arg]
            secret_key=SECRET,
            security={"cookie_secure": False},  # type: ignore[arg-type]
        ),
        backend=backend,
    )
    fort.set_user_model(StaffUser)
    fort.register(Product, admin.ModelAdmin, key="shop.product")
    if enabled:
        fort.enable_notifications(Notification)
    return fort


def mount(fort: FastFort) -> FastAPI:
    app = FastAPI()
    fort.mount(app)
    return app


@pytest.fixture
def fort(backend: SQLAlchemyBackend) -> FastFort:
    return make_fort(backend)


@pytest.fixture
async def client(fort: FastFort) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mount(fort)), base_url="http://testserver"
    ) as opened:
        await sign_in(opened)
        yield opened


def token_of(body: str) -> str:
    match = re.search(r'name="_csrf" value="([^"]+)"', body)
    assert match, body[:400]
    return match.group(1)


def ids_in(body: str) -> list[str]:
    """Each id once: the bell and the page both list the unread ones."""
    return list(dict.fromkeys(re.findall(r'/admin/notifications/([^/"]+)/open', body)))


async def test_no_bell_until_enabled(backend: SQLAlchemyBackend) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mount(make_fort(backend, enabled=False))),
        base_url="http://testserver",
    ) as client:
        await sign_in(client)
        assert "data-ff-bell" not in (await client.get("/admin/")).text
        assert (await client.get("/admin/notifications")).status_code == 404


async def test_notify_without_enabling_says_what_to_call(backend: SQLAlchemyBackend) -> None:
    with pytest.raises(ConfigurationError, match="enable_notifications"):
        await make_fort(backend, enabled=False).notify(1, "Hello")


async def test_the_bell_counts_what_is_unread(
    fort: FastFort, client: httpx.AsyncClient, staff_user: StaffUser
) -> None:
    assert await fort.notify(staff_user, "Export ready", url="/admin/shop.product/") == 1
    await fort.notify(staff_user.id, "Payment failed", level="error", body="Card declined")

    body = (await client.get("/admin/")).text
    assert "data-ff-bell" in body
    assert 'class="ff-bell__count" aria-hidden="true">2<' in body
    assert "Export ready" in body
    assert "ff-note--error" in body


async def test_opening_one_marks_it_read_and_follows_it(
    fort: FastFort, client: httpx.AsyncClient, staff_user: StaffUser
) -> None:
    await fort.notify(staff_user, "Export ready", url="/admin/shop.product/")
    page = (await client.get("/admin/notifications")).text
    (note_id,) = ids_in(page)

    opened = await client.post(
        f"/admin/notifications/{note_id}/open", data={"_csrf": token_of(page)}
    )
    assert opened.status_code == 303
    assert opened.headers["location"] == "/admin/shop.product/"
    assert "ff-bell__count" not in (await client.get("/admin/")).text


async def test_a_notification_cannot_redirect_off_site(
    fort: FastFort, client: httpx.AsyncClient, staff_user: StaffUser
) -> None:
    """A URL built from user-supplied text must not become an open redirect."""
    await fort.notify(staff_user, "Click me", url="https://evil.example/phish")
    page = (await client.get("/admin/notifications")).text
    (note_id,) = ids_in(page)
    opened = await client.post(
        f"/admin/notifications/{note_id}/open", data={"_csrf": token_of(page)}
    )
    assert opened.headers["location"] == "/admin/notifications"


async def test_mark_all_read_clears_the_bell(
    fort: FastFort, client: httpx.AsyncClient, staff_user: StaffUser
) -> None:
    await fort.notify([staff_user, staff_user.id], "Deduplicated")
    await fort.notify(staff_user, "Second")
    page = (await client.get("/admin/notifications")).text
    assert len(ids_in(page)) == 2

    cleared = await client.post(
        "/admin/notifications/read", data={"_csrf": token_of(page), "next": "/admin/"}
    )
    assert cleared.status_code == 303
    assert cleared.headers["location"] == "/admin/"
    page = (await client.get("/admin/notifications")).text
    assert "ff-bell__count" not in page
    # Read ones stay on the page, as history.
    assert page.count("is-read") == 2


async def test_somebody_elses_notification_is_a_404(
    fort: FastFort,
    client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Not 403: that would confirm the id exists and belongs to someone."""
    await fort.notify("999", "Not yours", url="/admin/")
    async with session_factory() as session:
        other = (await session.execute(select(Notification.id))).scalar_one()

    page = (await client.get("/admin/")).text
    assert "Not yours" not in page
    response = await client.post(
        f"/admin/notifications/{other}/open", data={"_csrf": token_of(page)}
    )
    assert response.status_code == 404

    await client.post("/admin/notifications/read", data={"_csrf": token_of(page)})
    async with session_factory() as session:
        unread = await session.scalar(select(func.count()).where(Notification.read_at.is_(None)))
    assert unread == 1


async def test_marking_needs_the_csrf_token(
    fort: FastFort, client: httpx.AsyncClient, staff_user: StaffUser
) -> None:
    await fort.notify(staff_user, "Guarded")
    response = await client.post("/admin/notifications/read", data={})
    assert response.status_code == 303
    assert "ff-bell__count" in (await client.get("/admin/")).text


async def test_an_unknown_level_is_refused(fort: FastFort, staff_user: StaffUser) -> None:
    with pytest.raises(ValueError, match="level"):
        await fort.notify(staff_user, "Odd", level="loud")  # type: ignore[arg-type]


def test_a_model_without_the_columns_names_them(backend: SQLAlchemyBackend) -> None:
    fort = make_fort(backend, enabled=False)
    with pytest.raises(ConfigurationError, match="read_at"):
        fort.enable_notifications(StaffUser)
