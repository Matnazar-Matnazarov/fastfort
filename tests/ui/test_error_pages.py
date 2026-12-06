"""The admin's 404s are pages, not JSON, when a browser asked.

Before, a stale bookmark to a deleted row showed `{"detail":"Not Found"}` on a
blank screen with no way back. The handler is application-wide, so the other
half of every test here is what it must *not* touch: a project's own routes,
and any request that did not ask for HTML.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from tests.conftest import sign_in
from tests.orm.models import Product, StaffUser

from fastfort import FastFort, FastFortSettings, admin
from fastfort.orm.sqlalchemy import SQLAlchemyBackend

SECRET = "n7Qw2xLp9vRt4KjM8sYzB3cF6hVdA1gE"
HTML = {"accept": "text/html,application/xhtml+xml"}


@pytest.fixture
async def client(
    backend: SQLAlchemyBackend, staff_user: StaffUser
) -> AsyncIterator[httpx.AsyncClient]:
    fort = FastFort(
        FastFortSettings(  # type: ignore[call-arg]
            secret_key=SECRET,
            security={"cookie_secure": False},  # type: ignore[arg-type]
        ),
        backend=backend,
    )
    fort.set_user_model(StaffUser)
    fort.register(Product, admin.ModelAdmin, key="shop.product")

    app = FastAPI()

    @app.get("/api/thing")
    async def thing() -> None:
        raise HTTPException(status_code=404, detail="No such thing")

    fort.mount(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as opened:
        await sign_in(opened)
        yield opened


async def test_a_missing_row_is_a_page(client: httpx.AsyncClient) -> None:
    response = await client.get("/admin/shop.product/999999/", headers=HTML)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Page not found" in response.text
    assert 'href="/admin/"' in response.text


async def test_an_unknown_model_is_a_page(client: httpx.AsyncClient) -> None:
    response = await client.get("/admin/no.such/", headers=HTML)
    assert response.status_code == 404
    assert "Page not found" in response.text


async def test_the_page_follows_the_chosen_language(client: httpx.AsyncClient) -> None:
    await client.post("/admin/language", data={"language": "uz", "next": "/admin/"})
    response = await client.get("/admin/shop.product/999999/", headers=HTML)
    assert "Sahifa topilmadi" in response.text


async def test_a_script_still_gets_json(client: httpx.AsyncClient) -> None:
    response = await client.get(
        "/admin/shop.product/999999/", headers={"accept": "application/json"}
    )
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"} or "detail" in response.json()


async def test_the_projects_own_routes_are_left_alone(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/thing", headers=HTML)
    assert response.status_code == 404
    assert response.json() == {"detail": "No such thing"}
