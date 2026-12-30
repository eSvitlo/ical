import logging
import re
from collections import defaultdict
from contextlib import suppress
from datetime import UTC, datetime, time, timedelta
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from aiocache import cached
from aiohttp import ClientSession, ClientTimeout
from quart import url_for

from . import EventTitle, Slot

logger = logging.getLogger(__name__)

DTEK_REGIONS = (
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


class OutageDataUa:
    URL_TEMPLATE = (
        "https://github.com/uapowerguardkit/outage-data-ua/"
        "raw/refs/heads/main/data/{region}.json"
    )

    REGION_MAP: ClassVar[dict[str, str]] = {
        "kyiv": "Київ",
        "kyiv-region": "Київщина",
        "dnipro": "Дніпро",
        "odesa": "Одеса",
    }
    CONFIRMED_STATES: ClassVar[set[str]] = {"no", "first", "second"}
    IGNORED_STATES: ClassVar[set[str]] = {
        "yes",
        "maybe",
        "mfirst",
        "msecond",
    }

    def __init__(self, cache_kwargs: dict | None = None):
        if cache_kwargs:
            self.planned_outages = cached(
                ttl=300,
                noself=True,
                **cache_kwargs,
            )(self.planned_outages)

    async def _get(self, region: str) -> dict[str, Any]:
        if region not in self.REGION_MAP:
            raise KeyError(f"Unsupported outage-data-ua region: {region}")

        url = self.URL_TEMPLATE.format(region=region)
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=15)) as session,
                session.get(url) as response,
            ):
                response.raise_for_status()
                try:
                    result = await response.json(content_type=None)
                except Exception as exc:
                    raise ValueError("Invalid JSON response") from exc
        except TimeoutError as exc:
            raise TimeoutError(
                f"Timed out fetching outage schedule for {region}"
            ) from exc
        except Exception as exc:
            if isinstance(exc, (KeyError, ValueError)):
                raise
            raise ConnectionError(
                f"HTTP request failed for outage-data-ua region {region}: {exc}"
            ) from exc

        if not isinstance(result, dict):
            raise TypeError("Unexpected outage-data-ua JSON schema")
        return result

    @staticmethod
    def _is_reliable(result: dict[str, Any]) -> bool:
        meta = result.get("meta")
        is_fallback = isinstance(meta, dict) and meta.get("fallback") is True
        if is_fallback:
            logger.warning("Fallback outage schedule received")

        status = result.get("lastUpdateStatus")
        if is_fallback and (
            not isinstance(status, dict) or status.get("ok") is not True
        ):
            logger.warning("Fallback outage schedule has no successful update status")
            return False
        if isinstance(status, dict) and status.get("ok") is False:
            logger.warning("Outage schedule update status is not ok")
            return False

        last_updated = result.get("lastUpdated")
        if is_fallback and not isinstance(last_updated, str):
            logger.warning("Fallback outage schedule has no update timestamp")
            return False
        if isinstance(last_updated, str):
            try:
                updated = datetime.fromisoformat(last_updated)
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=UTC)
                if datetime.now(UTC) - updated.astimezone(UTC) > timedelta(hours=48):
                    logger.warning(
                        "Outage schedule is stale: lastUpdated=%s",
                        last_updated,
                    )
                    return False
            except TypeError, ValueError:
                logger.warning("Invalid lastUpdated value: %r", last_updated)
                return False
        return True

    @staticmethod
    def _active_emergency(result: dict[str, Any]) -> bool:
        meta = result.get("meta")
        return isinstance(meta, dict) and (
            meta.get("emergency") is True and meta.get("bulletin") == "active"
        )

    @staticmethod
    def _public_group(source_group: str) -> str | None:
        match = re.fullmatch(r"GPV(.+)", source_group)
        return match.group(1) if match else None

    @staticmethod
    def _numeric_sort_key(group: str) -> tuple:
        parts = re.split(r"[.-]", group)
        return tuple(int(part) if part.isdigit() else 0 for part in parts)

    @classmethod
    def discover_groups(cls, result: dict[str, Any]) -> list[str]:
        source_groups: set[str] = set()
        preset = result.get("preset")
        if isinstance(preset, dict):
            sch_names = preset.get("sch_names")
            if isinstance(sch_names, dict):
                source_groups.update(sch_names)

        fact = result.get("fact")
        if isinstance(fact, dict):
            data = fact.get("data")
            if isinstance(data, dict):
                for groups in data.values():
                    if isinstance(groups, dict):
                        source_groups.update(groups)

        public_groups = {
            public
            for source in source_groups
            if (public := cls._public_group(source)) is not None
        }
        return sorted(public_groups, key=cls._numeric_sort_key)

    @staticmethod
    def _hour_bounds(
        base: datetime,
        hour: int,
        time_zone: Any,
    ) -> tuple[datetime, datetime] | None:
        if not isinstance(hour, int) or isinstance(hour, bool) or hour < 1 or hour > 24:
            return None

        if isinstance(time_zone, dict):
            bounds = time_zone.get(str(hour))
            if isinstance(bounds, list) and len(bounds) >= 3:
                try:

                    def minutes(value: str) -> int:
                        hour_text, minute_text = value.split(":")
                        return int(hour_text) * 60 + int(minute_text)

                    start_minutes = minutes(str(bounds[1]))
                    end_minutes = minutes(str(bounds[2]))
                    if end_minutes == 0:
                        end_minutes = 24 * 60
                    return (
                        base + timedelta(minutes=start_minutes),
                        base + timedelta(minutes=end_minutes),
                    )
                except TypeError, ValueError:
                    pass

        return (
            base + timedelta(hours=hour - 1),
            base + timedelta(hours=hour),
        )

    @staticmethod
    def _join_slots(slots: list[Slot]) -> list[Slot]:
        if not slots:
            return []

        joined = [slots[0]]
        for slot in sorted(slots, key=lambda item: item.dt_start):
            if slot is joined[0]:
                continue
            previous = joined[-1]
            if slot.dt_start == previous.dt_end:
                joined[-1] = Slot(
                    dt_start=previous.dt_start,
                    dt_end=slot.dt_end,
                )
            else:
                joined.append(slot)
        return joined

    def _parse_fact(
        self,
        result: dict[str, Any],
    ) -> dict[str, list[Slot]]:
        fact = result.get("fact")
        if not isinstance(fact, dict):
            logger.warning("Missing fact section in outage-data-ua response")
            return {}

        data = fact.get("data")
        if not isinstance(data, dict) or not data:
            logger.info("Outage-data-ua fact.data is missing or empty")
            return {}

        preset = result.get("preset")
        time_zone = preset.get("time_zone") if isinstance(preset, dict) else None
        zone = ZoneInfo("Europe/Kyiv")
        slots: dict[str, list[Slot]] = defaultdict(list)

        for timestamp_text, source_groups in data.items():
            if not isinstance(timestamp_text, str) or not isinstance(
                source_groups,
                dict,
            ):
                logger.warning("Invalid fact.data date entry: %r", timestamp_text)
                continue
            try:
                timestamp = int(timestamp_text)
                if timestamp < 0:
                    raise ValueError
                day = datetime.fromtimestamp(timestamp, tz=UTC).astimezone(zone)
            except OverflowError, OSError, TypeError, ValueError:
                logger.warning("Invalid schedule timestamp: %r", timestamp_text)
                continue

            base = datetime.combine(day.date(), time(), tzinfo=zone)
            for source_group, schedule in source_groups.items():
                public_group = self._public_group(source_group)
                if public_group is None:
                    continue
                if not isinstance(schedule, dict):
                    logger.warning(
                        "Invalid schedule for group %s on timestamp %s",
                        source_group,
                        timestamp_text,
                    )
                    continue

                for hour_text, state in schedule.items():
                    try:
                        hour = int(hour_text)
                    except TypeError, ValueError:
                        logger.warning(
                            "Invalid hourly entry %r for group %s",
                            hour_text,
                            source_group,
                        )
                        continue

                    if state not in self.CONFIRMED_STATES:
                        if state not in self.IGNORED_STATES:
                            logger.warning(
                                "Unknown outage state %r for group %s",
                                state,
                                source_group,
                            )
                        continue

                    bounds = self._hour_bounds(base, hour, time_zone)
                    if bounds is None:
                        logger.warning(
                            "Invalid hourly index %r for group %s",
                            hour_text,
                            source_group,
                        )
                        continue
                    start, end = bounds

                    if state == "first":
                        end = start + timedelta(minutes=30)
                    elif state == "second":
                        start = start + timedelta(minutes=30)

                    slots[public_group].append(Slot(dt_start=start, dt_end=end))

        return {
            group: self._join_slots(group_slots) for group, group_slots in slots.items()
        }

    async def planned_outages(self, region: str) -> dict[str, list[Slot]]:
        result = await self._get(region)
        if not self._is_reliable(result):
            return {}

        slots = self._parse_fact(result)
        if self._active_emergency(result):
            groups = self.discover_groups(result)
            zone = ZoneInfo("Europe/Kyiv")
            today = datetime.combine(
                datetime.now(zone).date(),
                time(),
                tzinfo=zone,
            )
            emergency_slot = Slot(
                dt_start=today,
                dt_end=today + timedelta(days=2),
                title=EventTitle.EMERGENCY,
            )
            for group in groups:
                slots[group] = [emergency_slot]
        return dict(slots)

    @staticmethod
    def region_for_dtek_network(network: str) -> str:
        for _, _, dtek_network, region in DTEK_REGIONS:
            if network == dtek_network:
                return region
        raise KeyError(f"Unsupported DTEK network: {network}")

    async def refresh_dtek_regions(self) -> None:
        for _, _, _, region in DTEK_REGIONS:
            with suppress(Exception):
                await self.planned_outages(region)

    async def networks(self) -> dict[str, dict[str, dict[str, str]]]:
        networks: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
        for region, display_name in self.REGION_MAP.items():
            try:
                source_data = await self._get(region)
            except TimeoutError, OSError, ValueError, KeyError, TypeError:
                logger.exception(
                    "Unable to load outage-data-ua groups for region %s",
                    region,
                )
                continue

            groups = self.discover_groups(source_data)
            if groups:
                networks[display_name]["outage-data-ua"] = {
                    group: url_for(
                        "outage_data_ua_calendar",
                        region=region,
                        group=group,
                    )
                    for group in groups
                }
        return dict(networks)

    async def dtek_networks(self) -> dict[str, dict[str, dict[str, str]]]:
        networks = await self.networks()
        dtek_networks = {}

        for region_name, provider_name, network, source_region in DTEK_REGIONS:
            source_region_name = self.REGION_MAP.get(source_region)
            providers = (
                networks.get(source_region_name, {}) if source_region_name else {}
            )
            groups = next(iter(providers.values()), {})
            dtek_networks[region_name] = {
                provider_name: {
                    group: url_for("dtek", network=network, group=group)
                    for group in sorted(groups, key=self._numeric_sort_key)
                }
            }
        return dtek_networks
