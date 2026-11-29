from __future__ import annotations

from datetime import time
import random

import pytest

from quickquip.chat.timezone_data import MAJOR_CITY_TZ_NAMES, TimezoneConfig
from quickquip.chat.timezone_reply import (
    build_timezone_reply,
    detect_kind,
    inspect_timezone_reply,
)
from quickquip.chat.timezones import (
    circular_diff_minutes,
    find_best_timezones,
    format_city_zh,
    format_location_zh,
)


def test_format_location_and_city_zh():
    assert format_location_zh("Asia/Shanghai") == "亚洲/上海"
    assert format_location_zh("Atlantic/Cape_Verde") == "大西洋/佛得角"
    assert format_city_zh("Asia/Shanghai") == "上海"
    assert format_city_zh("Atlantic/Cape_Verde") == "佛得角"


def test_find_best_timezones_shape_and_order(frozen_now):
    candidates = find_best_timezones(frozen_now, time(7, 30), limit=3)
    assert len(candidates) == 3
    for item in candidates:
        assert {"location_zh", "city_zh", "local_dt", "diff"} <= item.keys()
    assert candidates[0]["diff"] <= candidates[1]["diff"] <= candidates[2]["diff"]
    assert len({item["city_zh"] for item in candidates}) == 3


def test_find_best_timezones_weighted_prefers_major_cities(frozen_now):
    candidates = find_best_timezones(
        frozen_now,
        time(7, 30),
        limit=3,
        selection="weighted",
        rng=random.Random(42),
    )
    assert len(candidates) == 3
    # 同一 UTC 偏移内有知名城市时，首要结果应优先命中 MAJOR_CITY_TZ_NAMES
    assert candidates[0]["tz_name"] in MAJOR_CITY_TZ_NAMES


def test_circular_diff_minutes():
    assert circular_diff_minutes(0, 0) == 0
    assert circular_diff_minutes(100, 200) == 100
    # 跨午夜
    assert circular_diff_minutes(10, 1430) == 20


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("早安", "wake"),
        ("早安各位", "wake"),
        ("起床了", "wake"),
        ("我起床啦！", "wake"),
        ("刚醒", "wake"),
        ("我起了", "wake"),
        ("晚安", "sleep"),
        ("去睡觉了", "sleep"),
        ("困死了", "sleep"),
        ("睡啦~", "sleep"),
    ],
)
def test_detect_kind_positive_cases(text, expected):
    assert detect_kind(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "想起来了",
        "对不起了",
        "提醒了我一下",
        "风起了",
        "不想睡觉",
        "别睡觉了",
        "昨天睡觉太晚",
        "昨晚没睡好",
        "你快去睡觉",
        "睡了吗？",
        "早安晚安",
        "早安" + "今天发生了很多很多事" * 10,
    ],
)
def test_detect_kind_rejects_false_positives(text):
    assert detect_kind(text) is None


def test_timezone_disabled_by_default(frozen_now):
    default_cfg = TimezoneConfig()
    assert default_cfg.enabled is False
    assert build_timezone_reply("早安", sender_name="u", now=frozen_now, config=default_cfg) is None
    trace = inspect_timezone_reply("早安", sender_name="u", now=frozen_now, config=default_cfg)
    assert trace["status"] == "global_disabled"


def test_timezone_enabled_and_custom_template(frozen_now):
    cfg = TimezoneConfig(
        enabled=True,
        wake_templates=("{current_time}|{sender_name}|{primary}|{second}|{third}|{action}",),
        city_selection="deterministic",
    )
    res = build_timezone_reply("早安", sender_name="小明", now=frozen_now, config=cfg)
    assert res is not None
    assert res["rate_limit_key"] == "timezone_wake"
    assert res["reply"].startswith("2026-03-16 09:19|小明|")
    assert res["reply"].endswith("|起床")


def test_inspect_timezone_reply_explains_exclusion(frozen_now):
    cfg = TimezoneConfig(enabled=True)
    trace = inspect_timezone_reply("不想睡觉", sender_name="u", now=frozen_now, config=cfg)
    assert trace["status"] == "excluded"
    assert trace["reply_preview"] is None
