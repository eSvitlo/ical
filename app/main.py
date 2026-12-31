import asyncio
import logging
import os
from contextlib import suppress

from aiocache import Cache, cached
from aiocache.serializers import PickleSerializer
from aiohttp import ClientError, ClientSession
from icalendar import Calendar, Event
from quart import (
    Quart,
    Response,
    render_template,
    request,
    send_from_directory,
)
from redis.connection import parse_url

from .gcal import get_gcals
from .logger import HealthCheckFilter
from .providers import Browser, Group, Slots
from .providers.outage_data_ua import OutageDataUa
from .providers.yasno import YasnoBlackout

logging.getLogger("hypercorn.access").addFilter(HealthCheckFilter())


app = Quart(__name__)
app.json.ensure_ascii = False

app.add_url_rule(
    "/healthz",
    endpoint="health_check",
    view_func=lambda: "",
)


if redis_url := os.getenv("REDIS_URL"):
    cache_kwargs = {
        "cache": Cache.REDIS,
        **parse_url(redis_url),
        "serializer": PickleSerializer(),
    }
    cache_kwargs["endpoint"] = cache_kwargs.pop("host")
else:
    cache_kwargs = {"cache": Cache.MEMORY}

BROWSER_MAX_INACTIVITY = os.getenv("BROWSER_MAX_INACTIVITY")
BROWSER_MAX_REQUESTS = os.getenv("BROWSER_MAX_REQUESTS")

yasno_blackout = YasnoBlackout()
outage_data_ua = OutageDataUa(cache_kwargs)
enable_playwright = os.getenv("ENABLE_PLAYWRIGHT", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
browser = (
    Browser(
        max_inactivity=BROWSER_MAX_INACTIVITY,
        max_requests=BROWSER_MAX_REQUESTS,
    )
    if enable_playwright
    else None
)


@app.route("/favicon.ico")
@app.route("/robots.txt")
async def static_root() -> Response:
    return await send_from_directory(app.static_folder, request.path.lstrip("/"))


def response_filter(response: Response) -> bool:
    return response.status_code != 200


@app.route("/")
@cached(ttl=3600, skip_cache_func=response_filter, **cache_kwargs)
async def index() -> Response:
    try:
        regions = await yasno_blackout.regions()
        gcals = await get_gcals()
        data = await outage_data_ua.dtek_networks()
    except TimeoutError:
        return Response(status=504)
    except OSError, KeyError, TypeError, ClientError:
        app.logger.exception("Unexpected error while serving index")
        return Response(status=204)

    yasno_data = {
        region.value: {
            dso.name: {group.value: dso.link(group) for group in Group}
            for dso in region.dsos
        }
        for region in regions
    }

    data["Дніпро"]["ПрАТ «ПЕЕМ «Центральна енергетична компанія»"] = yasno_data[
        "Дніпро"
    ]["ЦЕК"]

    return Response(await render_template("index.html", data=data, gcals=gcals))


@app.route("/yasno/<int:region>/<int:dso>/<string:group>.ics")
@cached(ttl=60, skip_cache_func=response_filter, **cache_kwargs)
async def yasno(region: int, dso: int, group: str) -> Response:
    mapping = {
        3: {301: "dnem"},
        25: {902: "kem"},
    }

    with suppress(KeyError):
        dtek_network = mapping[region][dso]
        return await dtek(network=dtek_network, group=group)

    try:
        planned_outages = await yasno_blackout.planned_outages(
            region_id=region, dso_id=dso
        )
        slots = planned_outages[group]
    except TimeoutError:
        return Response(status=504)
    except OSError, KeyError, TypeError, ClientError:
        app.logger.exception("Unexpected error while serving Yasno outage calendar")
        return Response(status=204)

    return create_calendar("Yasno Blackout", group, slots)


@app.route("/dtek/<string:network>/<string:group>.ics")
@cached(ttl=60, skip_cache_func=response_filter, **cache_kwargs)
async def dtek(network: str, group: str) -> Response:
    try:
        region = outage_data_ua.region_for_dtek_network(network)
        planned_outages = await outage_data_ua.planned_outages(region)
        slots = planned_outages[group] if planned_outages else []
    except TimeoutError:
        return Response(status=504)
    except OSError, KeyError, TypeError, ValueError, ClientError:
        app.logger.exception("Unexpected error while serving DTEK outage calendar")
        return Response(status=204)

    return create_calendar("DTEK Shutdowns", group, slots)


@app.route("/outage-data-ua/<string:region>/<string:group>.ics")
@cached(ttl=60, skip_cache_func=response_filter, **cache_kwargs)
async def outage_data_ua_calendar(region: str, group: str) -> Response:
    try:
        planned_outages = await outage_data_ua.planned_outages(region)
        slots = planned_outages.get(group, [])
    except TimeoutError:
        return Response(status=504)
    except OSError, KeyError, TypeError, ValueError, ClientError:
        app.logger.exception("Unexpected error while serving outage-data-ua calendar")
        return Response(status=204)

    return create_calendar("Outage Data UA", group, slots)


def create_calendar(name: str, group: str, slots: list[Slots]) -> Response:
    cal = Calendar()
    cal.add("prodid", f"-//eSvitlo//{name} Calendar//UK")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", f"Світло (група {group})")
    cal.add("x-wr-timezone", "Europe/Kyiv")
    cal.add("x-published-ttl", "PT1H")
    cal.add("refresh-interval;value=duration", "PT1H")

    for slot in slots:
        event = Event()
        event.add("summary", slot.title)
        event.add("dtstart", slot.dt_start)
        event.add("dtend", slot.dt_end)

        cal.add_component(event)

    return Response(cal.to_ical(), mimetype="text/calendar")


@app.before_serving
async def startup():
    @app.add_background_task
    async def refresh_index_cache():
        async with app.test_request_context("/"):
            while True:
                with suppress(Exception):
                    await index()
                await asyncio.sleep(60)

    @app.add_background_task
    async def refresh_outage_data_cache():
        while True:
            with suppress(Exception):
                await outage_data_ua.refresh_dtek_regions()
            await asyncio.sleep(60)

    if public_healthcheck_endpoint := os.getenv("PUBLIC_HEALTHCHECK_ENDPOINT"):

        @app.add_background_task
        async def spin_up():
            async with ClientSession() as session:
                while True:
                    with suppress(Exception):
                        await session.get(public_healthcheck_endpoint)
                    await asyncio.sleep(60)

    if browser is not None:
        app.add_background_task(browser.run)


@app.after_serving
async def shutdown():
    if browser is not None:
        await browser.shutdown()
