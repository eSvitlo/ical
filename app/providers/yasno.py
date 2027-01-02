import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from aiohttp import ClientSession
from pydantic import BaseModel, TypeAdapter
from quart import url_for

from . import EventTitle, Group, emergency_slot, format_outage_duration


class Dso(BaseModel):
    id: int
    name: str
    region: Region | None = None

    def link(self, group: Group) -> str:
        return url_for("yasno", region=self.region.id, dso=self.id, group=group)


class Region(BaseModel):
    id: int
    value: str
    dsos: list[Dso]

    def set_region(self):
        for dso in self.dsos:
            dso.region = self
        return self


class SlotType(StrEnum):
    DEFINITE = "Definite"
    NOT_PLANNED = "NotPlanned"


class DayName(StrEnum):
    TODAY = "today"
    TOMORROW = "tomorrow"
    MONDAY = "0"
    TUESDAY = "1"
    WEDNESDAY = "2"
    THURSDAY = "3"
    FRIDAY = "4"
    SATURDAY = "5"
    SUNDAY = "6"


class DayStatus(StrEnum):
    SCHEDULE_APPLIES = "ScheduleApplies"
    WAITING_FOR_SCHEDULE = "WaitingForSchedule"
    EMERGENCY_SHUTDOWNS = "EmergencyShutdowns"
    NO_OUTAGES = "NoOutages"


class Slot(BaseModel):
    start: int
    end: int
    type: SlotType = SlotType.DEFINITE
    date_start: datetime = None
    date_end: datetime = None
    day_status: DayStatus = None

    @property
    def dt_start(self) -> datetime:
        return self.date_start + timedelta(minutes=self.start)

    @property
    def dt_end(self) -> datetime:
        return self.date_end + timedelta(minutes=self.end)

    @property
    def title(self) -> str:
        match self.day_status:
            case DayStatus.SCHEDULE_APPLIES:
                return (
                    f"{EventTitle.SCHEDULED} "
                    f"({format_outage_duration(self.dt_start, self.dt_end)})"
                )
            case DayStatus.EMERGENCY_SHUTDOWNS:
                return EventTitle.EMERGENCY
            case DayStatus.WAITING_FOR_SCHEDULE:
                return "Імовірне відключення світла"


class Day(BaseModel):
    slots: list[Slot]
    date: datetime
    status: DayStatus | None = None

    def get_slots(self) -> list[Slot]:
        match self.status:
            case DayStatus.NO_OUTAGES:
                return []
            case DayStatus.SCHEDULE_APPLIES | DayStatus.WAITING_FOR_SCHEDULE:
                for slot in self.slots:
                    slot.date_start = slot.date_end = self.date
                    slot.day_status = self.status
            case DayStatus.EMERGENCY_SHUTDOWNS:
                slot = Slot(
                    start=0,
                    end=1440,
                    date_start=self.date,
                    date_end=self.date,
                    day_status=self.status,
                )
                self.slots = [slot]
        return [
            slot
            for slot in self.slots
            if slot.type == SlotType.DEFINITE
            and slot.day_status != DayStatus.WAITING_FOR_SCHEDULE
        ]


class YasnoBlackout:
    URL = "https://app.yasno.ua/api/blackout-service/public/shutdowns"

    _REGIONS_TA = TypeAdapter(list[Region])
    _DAY_TA = TypeAdapter(Day)

    async def _get(self, *path, **params):
        url = "/".join(map(str, (self.URL, *path)))
        async with (
            ClientSession() as session,
            session.get(url, params=params) as response,
        ):
            return await response.json()

    async def regions(self) -> list[Region]:
        return [
            region.set_region()
            for region in self._REGIONS_TA.validate_python(
                await self._get("addresses/v2/regions")
            )
        ]

    async def planned_outages(self, region_id: int, dso_id: int):
        result = await self._get(
            "regions", region_id, "dsos", dso_id, "planned-outages"
        )

        groups: dict[Group, list[Slot]] = defaultdict(list)
        for group_id, day_data in result.items():
            for day_name in DayName:
                if day_name in day_data:
                    day_slots = self._DAY_TA.validate_python(
                        day_data[day_name]
                    ).get_slots()
                    slots = day_slots[:]
                    if groups[Group(group_id)] and slots:
                        last_slot = groups[Group(group_id)][-1]
                        next_slot = slots[0]
                        if (
                            last_slot.dt_end == next_slot.dt_start
                            and last_slot.type == next_slot.type
                            and last_slot.day_status == next_slot.day_status
                        ):
                            joined_slot = Slot(
                                start=last_slot.start,
                                end=next_slot.end,
                                date_start=last_slot.date_start,
                                date_end=next_slot.date_end,
                                day_status=last_slot.day_status,
                            )
                            groups[Group(group_id)] = groups[Group(group_id)][:-1]
                            slots = [joined_slot, *day_slots[1:]]
                    groups[Group(group_id)].extend(slots)

        return self._merge_emergency_days(dict(groups), result)

    @staticmethod
    def _merge_emergency_days(groups, result):
        zone = ZoneInfo("Europe/Kyiv")
        today = datetime.combine(
            datetime.now(zone).date(), datetime.min.time(), tzinfo=zone
        )
        merged = {}
        for group, slots in groups.items():
            emergency_dates = {
                slot.date_start.date()
                for slot in slots
                if slot.day_status == DayStatus.EMERGENCY_SHUTDOWNS
            }
            if today.date() not in emergency_dates:
                merged[group] = slots
                continue

            day_data = result.get(str(group), {})
            tomorrow_data = day_data.get(DayName.TOMORROW, {})
            tomorrow_status = (
                tomorrow_data.get("status")
                if isinstance(tomorrow_data, dict)
                else None
            )
            tomorrow_schedule = tomorrow_status in {
                DayStatus.SCHEDULE_APPLIES,
                DayStatus.NO_OUTAGES,
            }
            emergency = emergency_slot(tomorrow_schedule=tomorrow_schedule)
            tomorrow = today + timedelta(days=1)
            remaining = [
                slot
                for slot in slots
                if not (
                    slot.day_status == DayStatus.EMERGENCY_SHUTDOWNS
                    and today.date() <= slot.date_start.date() <= tomorrow.date()
                )
            ]
            merged[group] = [emergency, *remaining]
        return dict(merged)


if __name__ == "__main__":
    from pprint import pprint

    yb = YasnoBlackout()
    pprint(asyncio.run(yb.planned_outages(region_id=25, dso_id=902)))
