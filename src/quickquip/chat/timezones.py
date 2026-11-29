from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import random
import re
from zoneinfo import ZoneInfo, available_timezones

from quickquip.chat.timezone_data import MAJOR_CITY_TZ_NAMES, REGION_ZH, TZ_PART_ZH

_LATIN_RE = re.compile(r"[a-zA-Z]")
_SKIP_PREFIXES = ("Etc/", "GMT", "UTC", "Factory", "SystemV/")


@dataclass(frozen=True)
class _LocalizedTimezone:
    tz_name: str
    zone: ZoneInfo
    location_zh: str
    city_zh: str
    is_major: bool


_LOCALIZED_TIMEZONES_CACHE: tuple[_LocalizedTimezone, ...] | None = None


def circular_diff_minutes(a: int, b: int) -> int:
    return abs((a - b + 720) % 1440 - 720)


def format_location_zh(tz_name: str) -> str:
    parts = tz_name.split("/")
    region = REGION_ZH.get(parts[0], parts[0])
    local_parts = [TZ_PART_ZH.get(part, part.replace("_", "·")) for part in parts[1:]]
    if not local_parts:
        return region
    return f"{region}/{'/'.join(local_parts)}"


def format_city_zh(tz_name: str) -> str:
    parts = tz_name.split("/")
    if len(parts) <= 1:
        return REGION_ZH.get(parts[0], parts[0])

    local_parts = [TZ_PART_ZH.get(part, part.replace("_", "·")) for part in parts[1:]]
    return "/".join(local_parts)


def _get_localized_timezones() -> tuple[_LocalizedTimezone, ...]:
    global _LOCALIZED_TIMEZONES_CACHE
    if _LOCALIZED_TIMEZONES_CACHE is not None:
        return _LOCALIZED_TIMEZONES_CACHE

    entries: list[_LocalizedTimezone] = []
    for tz_name in sorted(available_timezones()):
        if tz_name.startswith(_SKIP_PREFIXES) or "/" not in tz_name:
            continue
        city_zh = format_city_zh(tz_name)
        if _LATIN_RE.search(city_zh):
            continue
        entries.append(
            _LocalizedTimezone(
                tz_name=tz_name,
                zone=ZoneInfo(tz_name),
                location_zh=format_location_zh(tz_name),
                city_zh=city_zh,
                is_major=tz_name in MAJOR_CITY_TZ_NAMES,
            )
        )
    _LOCALIZED_TIMEZONES_CACHE = tuple(entries)
    return _LOCALIZED_TIMEZONES_CACHE


def find_best_timezones(
    now_cst: datetime,
    target,
    limit: int = 3,
    *,
    selection: str = "deterministic",
    rng: random.Random | None = None,
):
    target_min = target.hour * 60 + target.minute
    candidates = []

    for entry in _get_localized_timezones():
        local_dt = now_cst.astimezone(entry.zone)
        local_min = local_dt.hour * 60 + local_dt.minute
        diff = circular_diff_minutes(local_min, target_min)
        candidates.append(
            {
                "tz_name": entry.tz_name,
                "location_zh": entry.location_zh,
                "city_zh": entry.city_zh,
                "local_dt": local_dt,
                "diff": diff,
                "_is_major": entry.is_major,
            }
        )

    if selection == "weighted":
        rand = rng or random
        # 同 UTC 偏移下优先知名城市，并在同一 (diff, is_major) 档位内随机抽样，
        # 避免字母序靠前的冷门子区常年霸榜。
        candidates.sort(
            key=lambda item: (item["diff"], 0 if item["_is_major"] else 1, rand.random())
        )
    else:
        candidates.sort(key=lambda item: (item["diff"], item["tz_name"]))

    unique_candidates = []
    seen_cities = set()
    for item in candidates:
        city_zh = item["city_zh"]
        if city_zh in seen_cities:
            continue
        seen_cities.add(city_zh)
        item.pop("_is_major", None)
        unique_candidates.append(item)
        if len(unique_candidates) >= limit:
            break

    return unique_candidates
