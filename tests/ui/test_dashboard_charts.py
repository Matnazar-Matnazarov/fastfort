"""`Chart`: a project's own numbers, in one to four series, and Chart.js on request.

The widget is the answer to "the dashboard draws what FastFort decided to
count". What is pinned here: a data function sees the page's `Context` and its
counting helpers; the shapes a function most naturally returns are accepted;
every kind renders without script; and Chart.js is strictly an upgrade -- it
adds one origin to the CSP, one script to one page, and leaves the server's
drawing underneath.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from tests.conftest import sign_in
from tests.orm.models import Product, StaffUser
from tests.orm.models import Status as ProductStatus

from fastfort import FastFort, FastFortSettings, admin
from fastfort.admin import Chart, ChartData, Context, Dataset
from fastfort.core.exceptions import ImproperlyConfigured
from fastfort.orm.sqlalchemy import SQLAlchemyBackend

SECRET = "n7Qw2xLp9vRt4KjM8sYzB3cF6hVdA1gE"
CDN = "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"

pytestmark = pytest.mark.usefixtures("seeded", "staff_user")


def build(backend: SQLAlchemyBackend, *widgets: Any, **ui: Any) -> FastAPI:
    fort = FastFort(
        FastFortSettings(  # type: ignore[call-arg]
            secret_key=SECRET,
            ui=ui,  # type: ignore[arg-type]
            security={"cookie_secure": False},  # type: ignore[arg-type]
        ),
        backend=backend,
    )
    fort.set_user_model(StaffUser)
    fort.register(Product, admin.ModelAdmin, key="shop.product")
    fort.set_dashboard(*widgets)
    app = FastAPI()
    fort.mount(app)
    return app


async def dashboard(app: FastAPI) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await sign_in(client)
        response = await client.get("/admin/")
    assert response.status_code == 200, response.text
    return response


async def by_status(ctx: Context) -> ChartData:
    """Counts through the page's own unit of work, in Django's lookup spelling."""
    published = await ctx.count(Product, status=ProductStatus.PUBLISHED)
    archived = await ctx.count(Product, status="archived")
    active = await ctx.count(Product, is_active=True, price__gte=10)
    return ChartData(
        ["Published", "Archived", "Active over 10"],
        [Dataset("Products", [published, archived, active])],
    )


async def test_a_data_function_counts_through_the_context(backend: SQLAlchemyBackend) -> None:
    body = (await dashboard(build(backend, Chart("Catalogue", by_status, kind="bar")))).text
    assert "Catalogue" in body
    # Two published, one archived, two active at 10 or more. The sr-only table
    # carries the exact numbers; one bar per label in the drawing.
    cells = re.findall(r'<th scope="row">([^<]+)</th>\s*<td>(\d+)</td>', body)
    assert cells == [("Published", "2"), ("Archived", "1"), ("Active over 10", "2")]
    assert body.count("ff-plot__bar ff-series--0") == 3


@pytest.mark.parametrize("kind", ["line", "area", "bar", "doughnut"])
async def test_every_kind_renders_without_script(backend: SQLAlchemyBackend, kind: str) -> None:
    data = ChartData(
        ["Mon", "Tue", "Wed"],
        [Dataset("Paid", [3, 5, 2]), Dataset("Refunded", [1, 0, 2])],
    )
    body = (await dashboard(build(backend, Chart("Week", data, kind=kind)))).text
    assert "data-ff-chart-fallback" in body
    expected = {
        "line": "ff-plot__line",
        "area": "ff-plot__area",
        "bar": "ff-plot__bar",
        "doughnut": "ff-donut__svg",
    }[kind]
    assert expected in body
    # No Chart.js configured: no canvas, no third-party script.
    assert "data-ff-chart-config" not in body
    assert "cdn.jsdelivr" not in body


async def test_two_series_are_told_apart_by_more_than_colour(backend: SQLAlchemyBackend) -> None:
    data = ChartData(["a", "b"], [Dataset("One", [1, 2]), Dataset("Two", [2, 1])])
    body = (await dashboard(build(backend, Chart("Two lines", data)))).text
    assert "ff-series--0" in body
    assert "ff-series--1" in body
    assert "ff-legend" in body


async def test_the_natural_shapes_are_accepted(backend: SQLAlchemyBackend) -> None:
    def as_dict(_: Context) -> dict[str, Any]:
        return {"labels": ["x", "y"], "Visits": [4, 7]}

    body = (await dashboard(build(backend, Chart("Visits", as_dict)))).text
    assert "Visits" in body
    assert ChartData.of((["a"], {"S": [1]})).datasets[0].label == "S"


def test_a_shape_that_is_not_a_chart_says_what_to_return() -> None:
    with pytest.raises(ImproperlyConfigured, match="ChartData"):
        ChartData.of([1, 2, 3])


async def test_a_lookup_on_a_missing_field_names_the_real_ones(backend: SQLAlchemyBackend) -> None:
    async def wrong(ctx: Context) -> ChartData:
        await ctx.count(Product, colour="red")
        raise AssertionError("unreachable")

    with pytest.raises(ImproperlyConfigured, match="Fields available"):
        await dashboard(build(backend, Chart("Broken", wrong)))


async def test_daily_follows_the_window(backend: SQLAlchemyBackend) -> None:
    seen: dict[str, Any] = {}

    async def per_day(ctx: Context) -> ChartData:
        labels, counts = await ctx.daily(StaffUser, is_staff=True)
        seen["labels"], seen["counts"] = labels, counts
        return ChartData(labels, [Dataset("Staff", counts)])

    await dashboard(build(backend, Chart("Staff", per_day)))
    assert len(seen["labels"]) == 30
    assert sum(seen["counts"]) == 1


async def test_returning_none_leaves_the_card_off(backend: SQLAlchemyBackend) -> None:
    body = (await dashboard(build(backend, Chart("Hidden", lambda _: None)))).text
    assert "Hidden" not in body


# ---------------------------------------------------------------------------
# Chart.js
# ---------------------------------------------------------------------------


async def test_chartjs_is_an_upgrade_over_the_svg(backend: SQLAlchemyBackend) -> None:
    data = ChartData(["a", "b"], [Dataset("One", [1, 2])])
    response = await dashboard(
        build(backend, Chart("Up", data, kind="bar"), chart_library="chartjs", chart_url=CDN)
    )
    body = response.text
    # The library and the glue, in that order, on this page.
    assert body.index(CDN) < body.index("fastfort-charts.js")
    # The numbers for the canvas, and the server's drawing still underneath.
    assert "data-ff-chart-config" in body
    assert "data-ff-chart-fallback" in body
    assert "&#34;kind&#34;:&#34;bar&#34;" in body or "&quot;kind&quot;:&quot;bar&quot;" in body
    # One origin added to script-src, and nothing else widened.
    csp = response.headers["content-security-policy"]
    assert "script-src 'self' https://cdn.jsdelivr.net;" in csp
    assert "connect-src 'self';" in csp


async def test_a_chart_can_keep_the_servers_drawing(backend: SQLAlchemyBackend) -> None:
    data = ChartData(["a", "b"], [Dataset("One", [1, 2])])
    body = (
        await dashboard(
            build(
                backend,
                Chart("Plain", data, renderer="svg"),
                chart_library="chartjs",
                chart_url=CDN,
            )
        )
    ).text
    assert "data-ff-chart-config" not in body


async def test_a_self_hosted_library_adds_no_origin(backend: SQLAlchemyBackend) -> None:
    data = ChartData(["a"], [Dataset("One", [1])])
    response = await dashboard(
        build(backend, Chart("Local", data), chart_library="chartjs", chart_url="/static/chart.js")
    )
    assert "script-src 'self';" in response.headers["content-security-policy"]


async def test_the_glue_is_only_on_the_dashboard(backend: SQLAlchemyBackend) -> None:
    app = build(backend, chart_library="chartjs", chart_url=CDN)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await sign_in(client)
        listing = (await client.get("/admin/shop.product/")).text
    assert "fastfort-charts.js" not in listing
    assert CDN not in listing


def test_a_library_without_a_script_is_a_startup_error() -> None:
    with pytest.raises(ValueError, match="chart_url"):
        FastFortSettings(  # type: ignore[call-arg]
            secret_key=SECRET,
            ui={"chart_library": "chartjs"},  # type: ignore[arg-type]
        )
