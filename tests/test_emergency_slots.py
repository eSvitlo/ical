import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.providers import EventTitle, Group, emergency_slot, yasno
from app.providers.dtek import DtekShutdownBase
from app.providers.outage_data_ua import OutageDataUa


def _midnight(day_offset: int = 0) -> datetime:
    zone = ZoneInfo("Europe/Kyiv")
    date = datetime.now(zone).date() + timedelta(days=day_offset)
    return datetime.combine(date, datetime.min.time(), tzinfo=zone)


def test_emergency_slot_ends_after_today_or_tomorrow_schedule():
    today = _midnight()

    today_only = emergency_slot(tomorrow_schedule=False)
    with_tomorrow_schedule = emergency_slot(tomorrow_schedule=True)

    assert today_only.title == EventTitle.EMERGENCY
    assert today_only.dt_start == today
    assert today_only.dt_end == today + timedelta(days=1)
    assert with_tomorrow_schedule.dt_start == today
    assert with_tomorrow_schedule.dt_end == today + timedelta(days=2)


def test_outage_data_ua_extends_emergency_only_for_groups_with_tomorrow_schedule():
    provider = OutageDataUa()
    today_timestamp = str(int(_midnight().timestamp()))
    tomorrow_timestamp = str(int(_midnight(1).timestamp()))
    result = {
        "meta": {"emergency": True, "bulletin": "active"},
        "preset": {
            "sch_names": {
                "GPV1.1": "1.1",
                "GPV2.1": "2.1",
            }
        },
        "fact": {
            "data": {
                today_timestamp: {
                    "GPV1.1": {"1": "yes"},
                    "GPV2.1": {"1": "yes"},
                },
                tomorrow_timestamp: {
                    "GPV1.1": {"1": "yes"},
                },
            }
        },
    }

    async def fake_get(region):
        return result

    provider._get = fake_get

    slots = asyncio.run(provider.planned_outages("kyiv"))
    assert slots["1.1"][0].title == EventTitle.EMERGENCY
    assert slots["1.1"][0].dt_end == _midnight(2)
    assert slots["2.1"][0].title == EventTitle.EMERGENCY
    assert slots["2.1"][0].dt_end == _midnight(1)


def test_legacy_dtek_extends_emergency_only_for_groups_with_tomorrow_schedule():
    today = _midnight()
    tomorrow = today + timedelta(days=1)
    outages = {
        str(int(today.timestamp())): {
            "GPV1.1": {"1": "yes"},
            "GPV2.1": {"1": "yes"},
        },
        str(int(tomorrow.timestamp())): {
            "GPV1.1": {"1": "yes"},
        },
    }

    class FakeBrowser:
        async def execute(self, job):
            return outages, True

    provider = DtekShutdownBase(FakeBrowser())
    provider.GROUP_MAP = {"GPV1.1": "1.1", "GPV2.1": "2.1"}

    slots = asyncio.run(provider.planned_outages())
    assert slots["1.1"][0].title == EventTitle.EMERGENCY
    assert slots["1.1"][0].dt_end == today + timedelta(days=2)
    assert slots["2.1"][0].title == EventTitle.EMERGENCY
    assert slots["2.1"][0].dt_end == tomorrow


@pytest.mark.parametrize(
    ("tomorrow_status", "expected_days"),
    [
        (yasno.yasno.DayStatus.SCHEDULE_APPLIES, 2),
        (yasno.DayStatus.NO_OUTAGES, 2),
        (yasno.DayStatus.WAITING_FOR_SCHEDULE, 1),
        (yasno.DayStatus.EMERGENCY_SHUTDOWNS, 1),
    ],
)
def test_yasno_emergency_span_depends_on_tomorrow_schedule(
    tomorrow_status,
    expected_days,
):
    today = _midnight()
    today_emergency = yasno.Slot(
        start=0,
        end=1440,
        date_start=today,
        date_end=today,
        day_status=yasno.DayStatus.EMERGENCY_SHUTDOWNS,
    )
    groups = {Group.G1_1: [today_emergency]}
    result = {
        "1.1": {
            "tomorrow": {
                "status": tomorrow_status,
                "slots": [],
                "date": _midnight(1).isoformat(),
            }
        }
    }

    merged = yasno.YasnoBlackout._merge_emergency_days(groups, result)

    assert len(merged[Group.G1_1]) == 1
    emergency = merged[Group.G1_1][0]
    assert emergency.title == EventTitle.EMERGENCY
    assert emergency.dt_start == today
    assert emergency.dt_end == today + timedelta(days=expected_days)
