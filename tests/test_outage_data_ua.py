import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.providers import Slot, format_outage_duration
from app.providers.outage_data_ua import DTEK_REGIONS, OutageDataUa

FIXTURE = Path(__file__).with_name("fixtures") / "kyiv.json"


def test_valid_source_and_dynamic_groups():
    provider = OutageDataUa()
    result = json.loads(FIXTURE.read_text())
    slots = provider._parse_fact(result)
    groups = provider.discover_groups(result)

    assert slots["1.1"]
    assert slots["2.1"]
    assert slots["10.1"] == []
    assert groups == ["1.1", "2.1", "10.1"]


def test_confirmed_states_and_uncertain_states():
    provider = OutageDataUa()
    slots = provider._parse_fact(
        {
            "fact": {
                "data": {
                    "1798668000": {
                        "GPV1.1": {
                            "1": "no",
                            "2": "first",
                            "3": "second",
                            "4": "yes",
                            "5": "maybe",
                            "6": "mfirst",
                            "7": "msecond",
                            "8": "unknown",
                        }
                    }
                }
            }
        }
    )["1.1"]

    assert len(slots) == 2
    assert (slots[0].dt_end - slots[0].dt_start).total_seconds() == 5400
    assert (slots[1].dt_end - slots[1].dt_start).total_seconds() == 1800


def test_yes_only_group_is_present_with_empty_slots():
    provider = OutageDataUa()
    slots = provider._parse_fact(
        {
            "fact": {
                "data": {
                    "1798668000": {
                        "GPV1.1": {
                            "1": "yes",
                            "2": "yes",
                        }
                    }
                }
            }
        }
    )

    assert slots == {"1.1": []}


def test_empty_fact_data_is_missing_schedule_data():
    provider = OutageDataUa()

    assert provider._parse_fact({"fact": {"data": {}}}) == {}


def test_gpv16_1_verified_schedule():
    provider = OutageDataUa()
    schedule = {
        "1": "no",
        "2": "no",
        "3": "no",
        "4": "no",
        "5": "yes",
        "6": "yes",
        "7": "yes",
        "8": "second",
        "9": "no",
        "10": "no",
        "11": "no",
        "12": "no",
        "13": "no",
        "14": "no",
        "15": "no",
        "16": "first",
        "17": "yes",
        "18": "yes",
        "19": "no",
        "20": "no",
        "21": "no",
        "22": "no",
        "23": "no",
        "24": "no",
    }
    slots = provider._parse_fact(
        {
            "meta": {"fallback": True},
            "fact": {"data": {"1798668000": {"GPV16.1": schedule}}},
        }
    )["16.1"]

    assert [
        (
            slot.dt_start.strftime("%H:%M"),
            slot.dt_end.strftime("%H:%M"),
        )
        for slot in slots
    ] == [
        ("00:00", "04:00"),
        ("07:30", "15:30"),
        ("18:00", "00:00"),
    ]


def test_consecutive_intervals_merge():
    provider = OutageDataUa()
    slots = provider._parse_fact(
        {"fact": {"data": {"1798668000": {"GPV1.1": {"1": "no", "2": "no"}}}}}
    )["1.1"]

    assert len(slots) == 1
    assert (slots[0].dt_end - slots[0].dt_start).total_seconds() == 7200


def test_join_slots_sorts_before_merging():
    zone = ZoneInfo("Europe/Kyiv")
    base = datetime(2026, 12, 31, tzinfo=zone)
    later = Slot(
        dt_start=base + timedelta(hours=1),
        dt_end=base + timedelta(hours=2),
    )
    earlier = Slot(
        dt_start=base,
        dt_end=base + timedelta(hours=1),
    )

    joined = OutageDataUa._join_slots([later, earlier])

    assert len(joined) == 1
    assert joined[0].dt_start == earlier.dt_start
    assert joined[0].dt_end == later.dt_end


def test_format_outage_duration():
    base = datetime(2026, 1, 1, tzinfo=UTC)

    assert format_outage_duration(base, base + timedelta(hours=7)) == "7 год"
    assert (
        format_outage_duration(base, base + timedelta(hours=5, minutes=30)) == "5,5 год"
    )
    assert format_outage_duration(base, base + timedelta(hours=1)) == "1 год"
    assert format_outage_duration(base, base + timedelta(minutes=30)) == "0,5 год"
    assert (
        Slot(dt_start=base, dt_end=base + timedelta(hours=7)).title
        == "Заплановане відключення світла (7 год)"
    )


def test_timezone_timestamp():
    provider = OutageDataUa()
    slot = provider._parse_fact(
        {"fact": {"data": {"1798668000": {"GPV1.1": {"1": "no"}}}}}
    )["1.1"][0]

    assert str(slot.dt_start.tzinfo) == "Europe/Kyiv"
    assert slot.dt_start.hour == 0
    assert slot.dt_start.date().isoformat() == "2026-12-31"


def test_nonstandard_time_zone_bounds_are_preserved():
    provider = OutageDataUa()
    slots = provider._parse_fact(
        {
            "fact": {"data": {"1798668000": {"GPV1.1": {"1": "no"}}}},
            "preset": {"time_zone": {"1": ["custom", "00:15", "01:15"]}},
        }
    )["1.1"]

    assert slots[0].dt_start.strftime("%H:%M") == "00:15"
    assert slots[0].dt_end.strftime("%H:%M") == "01:15"


@pytest.mark.parametrize("hour_text", ["invalid", "0", "25"])
def test_invalid_hour_raises_with_schedule_context(hour_text):
    provider = OutageDataUa()
    with pytest.raises(ValueError) as error:
        provider._parse_fact(
            {"fact": {"data": {"1798668000": {"GPV1.1": {hour_text: "no"}}}}}
        )

    message = str(error.value)
    assert "GPV1.1" in message
    assert "2026-12-31" in message
    assert hour_text in message


def test_missing_empty_and_invalid_fact_data():
    provider = OutageDataUa()
    with pytest.raises((KeyError, TypeError)):
        provider._parse_fact({})
    with pytest.raises(KeyError):
        provider._parse_fact({"fact": {}})
    assert provider._parse_fact({"fact": {"data": {}}}) == {}
    with pytest.raises(TypeError):
        provider._parse_fact({"fact": {"data": None}})
    with pytest.raises(ValueError):
        provider._parse_fact({"fact": {"data": {"bad": {"GPV1.1": {"1": "no"}}}}})


def test_fallback_without_status_is_still_parsed():
    provider = OutageDataUa()
    result = {
        "meta": {"fallback": True},
        "fact": {
            "data": {
                "1798668000": {
                    "GPV16.1": {
                        "1": "no",
                        "2": "no",
                    }
                }
            }
        },
    }
    assert len(provider._parse_fact(result)["16.1"]) == 1


def test_emergency_active_and_cleared():
    provider = OutageDataUa()
    assert provider._active_emergency(
        {"meta": {"emergency": True, "bulletin": "active"}}
    )
    assert not provider._active_emergency(
        {"meta": {"emergency": False, "bulletin": "cleared"}}
    )


def test_region_mapping_only_existing_regions():
    assert "lviv" not in {region for _, _, _, region in DTEK_REGIONS}
    assert DTEK_REGIONS == (
        ("Київ", "ПрАТ «ДТЕК Київські електромережі»", "kem", "kyiv"),
        (
            "Київщина",
            "ПрАТ «ДТЕК Київські регіональні електромережі»",
            "krem",
            "kyiv-region",
        ),
        ("Дніпро", "АТ «ДТЕК Дніпровські електромережі»", "dnem", "dnipro"),
        ("Одеса", "АТ «ДТЕК Одеські електромережі»", "oem", "odesa"),
    )


def test_dtek_network_config_methods():
    provider = OutageDataUa()
    assert {
        network: provider.region_for_dtek_network(network)
        for network in ("kem", "krem", "dnem", "oem")
    } == {
        "kem": "kyiv",
        "krem": "kyiv-region",
        "dnem": "dnipro",
        "oem": "odesa",
    }
    with pytest.raises(KeyError):
        provider.region_for_dtek_network("unsupported")


def test_dtek_networks_builds_ui_links_and_keeps_empty_regions(monkeypatch):
    import asyncio

    from app.main import app

    provider = OutageDataUa()
    groups = {
        "kyiv": ("GPV10.1", "GPV2.1", "GPV1.1"),
        "kyiv-region": (),
        "dnipro": (),
        "odesa": (),
    }

    async def fake_get(region):
        if region == "kyiv":
            return {
                "preset": {"sch_names": {group: group for group in groups[region]}},
                "fact": {"data": {}},
            }
        return {"fact": {"data": {}}, "preset": {"sch_names": {}}}

    monkeypatch.setattr(provider, "_get", fake_get)

    async def check():
        async with app.test_request_context("/"):
            result = await provider.dtek_networks()
        assert result["Київ"] == {
            "ПрАТ «ДТЕК Київські електромережі»": {
                "1.1": "/dtek/kem/1.1.ics",
                "2.1": "/dtek/kem/2.1.ics",
                "10.1": "/dtek/kem/10.1.ics",
            }
        }
        assert result["Київщина"] == {
            "ПрАТ «ДТЕК Київські регіональні електромережі»": {}
        }
        assert result["Дніпро"] == {"АТ «ДТЕК Дніпровські електромережі»": {}}
        assert result["Одеса"] == {"АТ «ДТЕК Одеські електромережі»": {}}

    asyncio.run(check())


def test_dtek_networks_discovers_real_upstream_groups(monkeypatch):
    import asyncio

    from app.main import app

    provider = OutageDataUa()
    calls = []
    upstream_group_ids = ("GPV1.1", "GPV2.1", "GPV10.1")

    async def fake_get(region):
        calls.append(region)
        return {
            "regionId": region,
            "lastUpdated": "2026-12-31T00:00:00Z",
            "fact": {
                "data": {
                    "1798668000": {group: {"1": "yes"} for group in upstream_group_ids}
                }
            },
            "preset": {
                "sch_names": {
                    group: f"Черга {group.removeprefix('GPV')}"
                    for group in upstream_group_ids
                }
            },
            "meta": {
                "fallback": True,
                "emergency": False,
                "bulletin": "cleared",
            },
            "lastUpdateStatus": {"ok": True},
        }

    monkeypatch.setattr(provider, "_get", fake_get)

    async def check():
        async with app.test_request_context("/"):
            dtek_data = await provider.dtek_networks()

        expected_groups = ("1.1", "2.1", "10.1")
        expected_mappings = (
            (
                "Київ",
                "ПрАТ «ДТЕК Київські електромережі»",
                "kem",
                "kyiv",
            ),
            (
                "Київщина",
                "ПрАТ «ДТЕК Київські регіональні електромережі»",
                "krem",
                "kyiv-region",
            ),
            (
                "Дніпро",
                "АТ «ДТЕК Дніпровські електромережі»",
                "dnem",
                "dnipro",
            ),
            (
                "Одеса",
                "АТ «ДТЕК Одеські електромережі»",
                "oem",
                "odesa",
            ),
        )
        assert calls == ["kyiv", "kyiv-region", "dnipro", "odesa"]
        for region_name, provider_name, network, upstream_region in expected_mappings:
            assert dtek_data[region_name][provider_name] == {
                group: f"/dtek/{network}/{group}.ics" for group in expected_groups
            }
            assert upstream_region in calls

    asyncio.run(check())


def test_refresh_dtek_regions_uses_all_four_regions(monkeypatch):
    import asyncio

    provider = OutageDataUa()
    calls = []

    async def fake_get(region):
        calls.append(region)
        return {"fact": {"data": {}}}

    monkeypatch.setattr(provider, "_get", fake_get)
    asyncio.run(provider.refresh_dtek_regions())
    asyncio.run(provider.refresh_dtek_regions())
    assert calls == [
        "kyiv",
        "kyiv-region",
        "dnipro",
        "odesa",
        "kyiv",
        "kyiv-region",
        "dnipro",
        "odesa",
    ]


def test_planned_outages_fetches_upstream_data_on_every_call(monkeypatch):
    import asyncio

    provider = OutageDataUa()
    calls = []

    async def fake_get(region):
        calls.append(region)
        return {"fact": {"data": {}}}

    monkeypatch.setattr(provider, "_get", fake_get)

    async def check():
        assert await provider.planned_outages("kyiv") == {}
        assert await provider.planned_outages("kyiv") == {}

    asyncio.run(check())
    assert calls == ["kyiv", "kyiv"]


def test_existing_dtek_and_new_provider_remain():
    from app.main import app

    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/dtek/<string:network>/<string:group>.ics" in rules


def test_dtek_endpoints_call_mapped_upstream_regions(monkeypatch):
    import asyncio

    from app.main import app, outage_data_ua

    calls = []

    async def fake_planned_outages(region):
        calls.append(region)
        return {"1.1": []}

    monkeypatch.setattr(
        outage_data_ua,
        "planned_outages",
        fake_planned_outages,
    )

    async def check():
        client = app.test_client()
        for network in ("kem", "krem", "dnem", "oem"):
            response = await client.get(f"/dtek/{network}/1.1.ics")
            assert response.status_code == 200

    asyncio.run(check())
    assert calls == ["kyiv", "kyiv-region", "dnipro", "odesa"]


@pytest.mark.parametrize(
    ("planned_outages", "group", "status_code"),
    [
        ({}, "1.1", 204),
        ({"1.1": []}, "1.1", 200),
        ({"2.1": []}, "1.1", 204),
    ],
)
def test_dtek_route_distinguishes_missing_and_empty_schedules(
    monkeypatch,
    planned_outages,
    group,
    status_code,
):
    import asyncio

    import app.main as main_module

    async def fake_planned_outages(region):
        return planned_outages

    monkeypatch.setattr(
        main_module.outage_data_ua,
        "planned_outages",
        fake_planned_outages,
    )

    async def check():
        await main_module.dtek.cache.clear()
        try:
            response = await main_module.app.test_client().get(f"/dtek/kem/{group}.ics")
            assert response.status_code == status_code
        finally:
            await main_module.dtek.cache.clear()

    asyncio.run(check())


def test_dtek_route_does_not_cache_204_response(monkeypatch):
    import asyncio

    import app.main as main_module

    calls = 0

    async def fake_get(region):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"fact": {}}
        return {"fact": {"data": {"1798668000": {"GPV1.1": {"1": "yes"}}}}}

    monkeypatch.setattr(main_module.outage_data_ua, "_get", fake_get)

    async def check():
        await main_module.dtek.cache.clear()
        try:
            client = main_module.app.test_client()
            first = await client.get("/dtek/kem/1.1.ics")
            second = await client.get("/dtek/kem/1.1.ics")
            assert first.status_code == 204
            assert second.status_code == 200
        finally:
            await main_module.dtek.cache.clear()

    asyncio.run(check())
    assert calls == 2


def test_dtek_route_caches_200_response(monkeypatch):
    import asyncio

    import app.main as main_module

    calls = 0

    async def fake_get(region):
        nonlocal calls
        calls += 1
        return {"fact": {"data": {"1798668000": {"GPV1.1": {"1": "yes"}}}}}

    monkeypatch.setattr(main_module.outage_data_ua, "_get", fake_get)

    async def check():
        await main_module.dtek.cache.clear()
        try:
            client = main_module.app.test_client()
            first = await client.get("/dtek/kem/1.1.ics")
            second = await client.get("/dtek/kem/1.1.ics")
            assert first.status_code == second.status_code == 200
            assert await first.get_data() == await second.get_data()
        finally:
            await main_module.dtek.cache.clear()

    asyncio.run(check())
    assert calls == 1


def test_dtek_ics_returns_empty_calendar_for_yes_only_schedule(monkeypatch):
    import asyncio

    import app.main as main_module

    async def fake_get(region):
        return {
            "fact": {
                "data": {
                    "1798668000": {
                        "GPV1.1": {
                            "1": "yes",
                        }
                    }
                }
            }
        }

    monkeypatch.setattr(main_module.outage_data_ua, "_get", fake_get)

    async def check():
        await main_module.dtek.cache.clear()
        try:
            response = await main_module.app.test_client().get("/dtek/kem/1.1.ics")
            body = await response.get_data(as_text=True)
            assert response.status_code == 200
            assert response.mimetype == "text/calendar"
            assert "BEGIN:VCALENDAR" in body
            assert "END:VCALENDAR" in body
            assert "BEGIN:VEVENT" not in body
        finally:
            await main_module.dtek.cache.clear()

    asyncio.run(check())


def test_routes_handle_aiohttp_client_errors(monkeypatch):
    import asyncio

    from aiohttp import ClientError

    import app.main as main_module

    async def fail(*args, **kwargs):
        raise ClientError("network failed")

    monkeypatch.setattr(main_module.yasno_blackout, "regions", fail)
    monkeypatch.setattr(main_module.yasno_blackout, "planned_outages", fail)
    monkeypatch.setattr(main_module.outage_data_ua, "planned_outages", fail)

    async def check():
        await main_module.index.cache.clear()
        await main_module.yasno.cache.clear()
        await main_module.dtek.cache.clear()
        client = main_module.app.test_client()
        for path in (
            "/",
            "/yasno/1/100/G1.1.ics",
            "/dtek/kem/1.1.ics",
        ):
            response = await client.get(path)
            assert response.status_code == 204

    asyncio.run(check())


def test_dtek_route_returns_204_for_invalid_fact(monkeypatch):
    import asyncio

    import app.main as main_module

    async def invalid_fact(region):
        return {"fact": {}}

    monkeypatch.setattr(main_module.outage_data_ua, "_get", invalid_fact)

    async def check():
        await main_module.dtek.cache.clear()
        try:
            response = await main_module.app.test_client().get("/dtek/kem/1.1.ics")
            assert response.status_code == 204
        finally:
            await main_module.dtek.cache.clear()

    asyncio.run(check())


def test_dtek_ics_parses_fallback_schedule_and_lists_all_regions(monkeypatch):
    import asyncio

    import app.main as main_module
    from app.main import app

    provider = main_module.outage_data_ua
    zone = ZoneInfo("Europe/Kyiv")
    today = datetime.combine(datetime.now(zone).date(), time(), tzinfo=zone)
    timestamp = str(int(today.timestamp()))
    last_updated = datetime.now(UTC).isoformat()
    groups_by_region = {
        region: "GPV16.1" if region == "kyiv" else "GPV1.1"
        for _, _, _, region in DTEK_REGIONS
    }

    async def fake_get(region):
        source_group = groups_by_region[region]
        return {
            "regionId": region,
            "lastUpdated": last_updated,
            "fact": {
                "update": None,
                "today": int(timestamp),
                "data": {timestamp: {source_group: {"1": "no"}}},
            },
            "preset": {
                "sch_names": {
                    source_group: f"Черга {source_group.removeprefix('GPV')}"
                },
                "time_zone": {"1": ["1", "00:00", "01:00"]},
            },
            "meta": {
                "fallback": True,
                "emergency": False,
                "bulletin": "cleared",
            },
            "lastUpdateStatus": {
                "status": "parsed",
                "ok": True,
                "code": 200,
            },
        }

    monkeypatch.setattr(provider, "_get", fake_get)

    async def check():
        await main_module.dtek.cache.clear()
        try:
            async with app.test_request_context("/"):
                ui_data = await provider.dtek_networks()

            for region_name, provider_name, network, upstream_region in DTEK_REGIONS:
                group = "16.1" if upstream_region == "kyiv" else "1.1"
                assert ui_data[region_name][provider_name] == {
                    group: f"/dtek/{network}/{group}.ics"
                }

            response = await app.test_client().get("/dtek/kem/16.1.ics")
            assert response.status_code == 200
            body = await response.get_data(as_text=True)
            assert "BEGIN:VEVENT" in body
            assert "SUMMARY:Заплановане відключення світла" in body
        finally:
            await main_module.dtek.cache.clear()

    asyncio.run(check())


def test_main_does_not_import_old_dtek_provider(monkeypatch):
    import app.main as main_module

    assert not hasattr(main_module, "dtek_shutdowns")
    assert hasattr(main_module, "Browser")


def test_index_builds_only_existing_dtek_region_shapes(monkeypatch):
    import asyncio

    import app.main as main_module
    from app.main import app, outage_data_ua
    from app.providers.yasno import Dso, Region

    async def fake_dtek_networks():
        return {
            "Київ": {
                "ПрАТ «ДТЕК Київські електромережі»": {
                    "1.1": "/dtek/kem/1.1.ics",
                    "10.1": "/dtek/kem/10.1.ics",
                }
            },
            "Київщина": {
                "ПрАТ «ДТЕК Київські регіональні електромережі»": {
                    "1.1": "/dtek/krem/1.1.ics"
                }
            },
            "Дніпро": {
                "АТ «ДТЕК Дніпровські електромережі»": {"1.1": "/dtek/dnem/1.1.ics"}
            },
            "Одеса": {"АТ «ДТЕК Одеські електромережі»": {"1.1": "/dtek/oem/1.1.ics"}},
        }

    async def fake_regions():
        dso = Dso(id=301, name="ЦЕК")
        region = Region(id=3, value="Дніпро", dsos=[dso])
        dso.region = region
        return [region]

    async def fake_gcals():
        return {}

    monkeypatch.setattr(outage_data_ua, "dtek_networks", fake_dtek_networks)
    monkeypatch.setattr(main_module.yasno_blackout, "regions", fake_regions)
    monkeypatch.setattr(main_module, "get_gcals", fake_gcals)

    async def check():
        client = app.test_client()
        response = await client.get("/")
        assert response.status_code == 200
        body = await response.get_data(as_text=True)
        for region, provider, network in (
            ("Київ", "ПрАТ «ДТЕК Київські електромережі»", "kem"),
            (
                "Київщина",
                "ПрАТ «ДТЕК Київські регіональні електромережі»",
                "krem",
            ),
            ("Дніпро", "АТ «ДТЕК Дніпровські електромережі»", "dnem"),
            ("Одеса", "АТ «ДТЕК Одеські електромережі»", "oem"),
        ):
            assert region in body
            assert provider in body
            assert f"/dtek/{network}/1.1.ics" in body
        assert "outage-data-ua</" not in body
        assert "Львів" not in body

    asyncio.run(check())


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        ("1", True),
        ("true", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        (None, False),
    ],
)
def test_playwright_startup_and_shutdown(monkeypatch, value, enabled):
    import asyncio
    import importlib

    from app import providers

    if value is None:
        monkeypatch.delenv("ENABLE_PLAYWRIGHT", raising=False)
    else:
        monkeypatch.setenv("ENABLE_PLAYWRIGHT", value)

    instances = []

    class FakeBrowser:
        def __init__(self, **kwargs):
            self.run_calls = 0
            self.shutdown_calls = 0
            instances.append(self)

        async def run(self):
            self.run_calls += 1

        async def shutdown(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(providers, "Browser", FakeBrowser)
    module = importlib.reload(importlib.import_module("app.main"))
    scheduled = []
    run_tasks = []

    def add_background_task(task):
        scheduled.append(task)
        if getattr(task, "__name__", None) == "run":
            run_tasks.append(asyncio.create_task(task()))
        return task

    monkeypatch.setattr(module.app, "add_background_task", add_background_task)
    monkeypatch.setenv("PUBLIC_HEALTHCHECK_ENDPOINT", "https://healthcheck.invalid/")

    async def check_lifecycle():
        await module.startup()
        scheduled_names = {getattr(task, "__name__", "") for task in scheduled}
        assert {
            "refresh_index_cache",
            "refresh_outage_data_cache",
            "spin_up",
        } <= scheduled_names

        browser_tasks = [
            task
            for task in scheduled
            if getattr(task, "__self__", None) is module.browser
            and getattr(task, "__name__", None) == "run"
        ]
        assert bool(browser_tasks) is enabled
        assert (module.browser is not None) is enabled
        assert len(instances) == int(enabled)

        if run_tasks:
            await asyncio.gather(*run_tasks)
        await module.shutdown()

    asyncio.run(check_lifecycle())
    if enabled:
        assert instances[0].shutdown_calls == 1
        assert instances[0].run_calls == 1
    else:
        assert not instances
