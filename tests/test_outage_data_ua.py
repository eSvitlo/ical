import json
from pathlib import Path

from app.providers.outage_data_ua import OutageDataUa

FIXTURE = Path(__file__).with_name("fixtures") / "kyiv.json"


def test_valid_source_and_dynamic_groups():
    provider = OutageDataUa()
    result = json.loads(FIXTURE.read_text())
    slots = provider._parse_fact(result)
    groups = provider.discover_groups(result)

    assert slots["1.1"]
    assert slots["2.1"]
    assert "10.1" not in slots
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


def test_consecutive_intervals_merge():
    provider = OutageDataUa()
    slots = provider._parse_fact(
        {"fact": {"data": {"1798668000": {"GPV1.1": {"1": "no", "2": "no"}}}}}
    )["1.1"]

    assert len(slots) == 1
    assert (slots[0].dt_end - slots[0].dt_start).total_seconds() == 7200


def test_timezone_timestamp():
    provider = OutageDataUa()
    slot = provider._parse_fact(
        {"fact": {"data": {"1798668000": {"GPV1.1": {"1": "no"}}}}}
    )["1.1"][0]

    assert str(slot.dt_start.tzinfo) == "Europe/Kyiv"
    assert slot.dt_start.hour == 0
    assert slot.dt_start.date().isoformat() == "2026-12-31"


def test_missing_empty_and_invalid_fact_data():
    provider = OutageDataUa()
    assert provider._parse_fact({}) == {}
    assert provider._parse_fact({"fact": {}}) == {}
    assert provider._parse_fact({"fact": {"data": {}}}) == {}
    assert (
        provider._parse_fact({"fact": {"data": {"bad": {"GPV1.1": {"1": "no"}}}}}) == {}
    )


def test_fallback_stale_and_failed_status():
    provider = OutageDataUa()
    assert not provider._is_reliable({"meta": {"fallback": True}})
    assert not provider._is_reliable({"lastUpdateStatus": {"ok": False}})
    assert not provider._is_reliable({"lastUpdated": "2020-01-01T00:00:00Z"})


def test_emergency_active_and_cleared():
    provider = OutageDataUa()
    assert provider._active_emergency(
        {"meta": {"emergency": True, "bulletin": "active"}}
    )
    assert not provider._active_emergency(
        {"meta": {"emergency": False, "bulletin": "cleared"}}
    )


def test_region_mapping_only_existing_regions():
    provider = OutageDataUa()
    assert provider.REGION_MAP == {
        "kyiv": "Київ",
        "kyiv-region": "Київщина",
        "dnipro": "Дніпро",
        "odesa": "Одеса",
    }
    assert "lviv" not in provider.REGION_MAP


def test_existing_dtek_and_new_provider_remain():
    from app.main import app

    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/dtek/<string:network>/<string:group>.ics" in rules
    assert "/outage-data-ua/<string:region>/<string:group>.ics" in rules
