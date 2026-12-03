"""时区中文映射表、常见城市集合与作息检测配置模型。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time
import re
import string

DEFAULT_WAKE_TARGET = time(7, 30)
DEFAULT_SLEEP_TARGET = time(23, 30)
DEFAULT_MAX_MESSAGE_LENGTH = 40

# 结构化正则边界：
# 1) 明确问候语（早安/早上好/早呀/早哇）在短消息中直接命中；
# 2) 无歧义动作词（起床/睡醒/醒来/苏醒）；
# 3) 短歧义词（醒了/醒啦/起了/起啦）要求前缀为句首、标点或第一人称/时间副词，
#    避免误伤“想起来了”“对不起了”“提醒了”“风起了”等常见词。
DEFAULT_WAKE_PATTERNS: tuple[str, ...] = (
    r"(?:^|[\s，,。！!？?~～、])(?:早安|早上好|早呀|早哇)(?:$|[\s，,。！!？?~～、各位大家伙儿们呀哇哦啊哈]+)",
    r"(?:^|[\s，,。！!？?~～、])(?:我|刚|终于|才|要|准备)?(?:起床|睡醒|醒来|苏醒)(?:了|啦|咯|喽|呀|哇|哦|啊)?(?:$|[\s，,。！!？?~～、]+)",
    r"(?:^|[\s，,。！!？?~～、])(?:我|终于|才)?(?:刚醒|刚起)(?:了|啦|呀|哇|哦|啊)?(?:$|[\s，,。！!？?~～、]+)",
    r"(?:^|[\s，,。！!？?~～、])(?:我|刚|终于|才)?(?:醒了|醒啦|起了|起啦)(?:$|[\s，,。！!？?~～、呀哇哦啊哈]+)",
)

DEFAULT_SLEEP_PATTERNS: tuple[str, ...] = (
    r"(?:^|[\s，,。！!？?~～、])晚安(?:$|[\s，,。！!？?~～、各位大家伙儿们呀哇哦啊哈]+)",
    r"(?:^|[\s，,。！!？?~～、])(?:我|要|准备|打算|去|先|滚去|回屋|上床)?(?:睡觉|睡了|睡啦|睡咯|睡喽|入睡|就寝|眠了|困了|困死了|好困)(?:了|啦|咯|喽|去|呀|哇|哦|啊)?(?:$|[\s，,。！!？?~～、]+)",
)

# 排除语境：否定词、过去/将来时、他人主语、疑问句末尾问号。
DEFAULT_EXCLUDE_PATTERNS: tuple[str, ...] = (
    r"(?:不想|不要|别|没|还没|不|无法|不能|难以|睡不着|起不来|醒不来)",
    r"(?:你|他|她|它|TA|ta|你们|他们|大家|群友|谁)(?:快去|去|还|已经|刚|在|要|别|没|睡|起|醒)",
    r"(?:昨天|昨晚|前天|上周|以前|上次|明天|今晚)",
    r"[？?]\s*$",
)

DEFAULT_WAKE_TEMPLATES: tuple[str, ...] = (
    "现在是北京时间{current_time}，位于{primary}的@{sender_name} 要起床了。"
    "TA也有可能在{second}或{third}。",
)

DEFAULT_SLEEP_TEMPLATES: tuple[str, ...] = (
    "现在是北京时间{current_time}，位于{primary}的@{sender_name} 要睡觉了。"
    "TA也有可能在{second}或{third}。",
)

VALID_CITY_SELECTIONS = frozenset({"weighted", "deterministic"})

# 覆盖各主要 UTC 偏移的常见/知名城市，用于 weighted 模式下优先于冷门二级子区。
MAJOR_CITY_TZ_NAMES: frozenset[str] = frozenset(
    {
        # 亚洲
        "Asia/Shanghai",
        "Asia/Tokyo",
        "Asia/Seoul",
        "Asia/Singapore",
        "Asia/Hong_Kong",
        "Asia/Taipei",
        "Asia/Bangkok",
        "Asia/Jakarta",
        "Asia/Manila",
        "Asia/Kuala_Lumpur",
        "Asia/Ho_Chi_Minh",
        "Asia/Kolkata",
        "Asia/Dhaka",
        "Asia/Karachi",
        "Asia/Dubai",
        "Asia/Riyadh",
        "Asia/Tehran",
        "Asia/Jerusalem",
        "Asia/Istanbul",
        "Asia/Almaty",
        "Asia/Vladivostok",
        # 欧洲
        "Europe/London",
        "Europe/Paris",
        "Europe/Berlin",
        "Europe/Rome",
        "Europe/Madrid",
        "Europe/Amsterdam",
        "Europe/Zurich",
        "Europe/Vienna",
        "Europe/Stockholm",
        "Europe/Warsaw",
        "Europe/Athens",
        "Europe/Helsinki",
        "Europe/Moscow",
        "Europe/Lisbon",
        "Europe/Dublin",
        "Europe/Prague",
        # 非洲
        "Africa/Cairo",
        "Africa/Johannesburg",
        "Africa/Nairobi",
        "Africa/Lagos",
        "Africa/Casablanca",
        # 美洲
        "America/New_York",
        "America/Chicago",
        "America/Denver",
        "America/Los_Angeles",
        "America/Anchorage",
        "America/Toronto",
        "America/Vancouver",
        "America/Mexico_City",
        "America/Sao_Paulo",
        "America/Buenos_Aires",
        "America/Santiago",
        "America/Lima",
        "America/Bogota",
        "America/Havana",
        "America/Halifax",
        # 大洋洲 / 太平洋 / 大西洋 / 印度洋
        "Australia/Sydney",
        "Australia/Melbourne",
        "Australia/Brisbane",
        "Australia/Perth",
        "Australia/Adelaide",
        "Pacific/Auckland",
        "Pacific/Honolulu",
        "Pacific/Fiji",
        "Pacific/Guam",
        "Atlantic/Reykjavik",
        "Atlantic/Azores",
        "Indian/Maldives",
    }
)


@dataclass(frozen=True)
class TimezoneConfig:
    """作息检测（时区猜测）配置。干净部署默认关闭（enabled=False）。"""

    enabled: bool = False
    wake_target: time = DEFAULT_WAKE_TARGET
    sleep_target: time = DEFAULT_SLEEP_TARGET
    max_message_length: int = DEFAULT_MAX_MESSAGE_LENGTH
    wake_patterns: tuple[str, ...] = DEFAULT_WAKE_PATTERNS
    sleep_patterns: tuple[str, ...] = DEFAULT_SLEEP_PATTERNS
    exclude_patterns: tuple[str, ...] = DEFAULT_EXCLUDE_PATTERNS
    wake_templates: tuple[str, ...] = DEFAULT_WAKE_TEMPLATES
    sleep_templates: tuple[str, ...] = DEFAULT_SLEEP_TEMPLATES
    city_selection: str = "weighted"


def _parse_hhmm(raw: object, field_name: str, default: time) -> time:
    if raw is None:
        return default
    if isinstance(raw, time):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"timezone.{field_name} 须为 'HH:MM' 字符串，当前为 {raw!r}")
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw)
    if not match:
        raise ValueError(f"timezone.{field_name} 格式无效（需 HH:MM）：{raw!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"timezone.{field_name} 时间越界：{raw!r}")
    return time(hour, minute)


def _parse_pattern_list(
    raw: object,
    field_name: str,
    default: tuple[str, ...],
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if raw is None:
        return default
    if not isinstance(raw, list) or not all(isinstance(p, str) and p for p in raw):
        raise ValueError(f"timezone.{field_name} 须为非空字符串列表")
    if not allow_empty and not raw:
        raise ValueError(f"timezone.{field_name} 不能为空列表")
    for idx, pattern in enumerate(raw):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(
                f"timezone.{field_name}[{idx}] 正则语法错误（{pattern!r}）：{exc}"
            ) from exc
    return tuple(raw)


def _validate_format_template(template: str, label: str) -> None:
    try:
        for _, field_name, _, _ in string.Formatter().parse(template):
            if field_name is None:
                continue
            if field_name == "" or field_name.isdigit():
                raise ValueError(
                    f"{label} 不支持位置占位符 {{{field_name}}}，请使用命名变量或 $1"
                )
    except ValueError as exc:
        raise ValueError(f"{label} 模板格式无效（{template!r}）：{exc}") from exc


def _parse_template_list(
    raw: object,
    field_name: str,
    default: tuple[str, ...],
) -> tuple[str, ...]:
    if raw is None:
        return default
    if (
        not isinstance(raw, list)
        or not raw
        or not all(isinstance(t, str) and t.strip() for t in raw)
    ):
        raise ValueError(f"timezone.{field_name} 须为非空模板字符串列表")
    for idx, tmpl in enumerate(raw):
        _validate_format_template(tmpl, f"timezone.{field_name}[{idx}]")
    return tuple(raw)


def parse_timezone_config(raw: object) -> TimezoneConfig:
    """解析并校验 chat_rules.toml 中的 [timezone] 段。"""
    if raw is None:
        return TimezoneConfig()
    if not isinstance(raw, dict):
        raise ValueError("timezone 配置段须为表（dict）")

    enabled_raw = raw.get("enabled", False)
    if not isinstance(enabled_raw, bool):
        raise ValueError(f"timezone.enabled 须为布尔值，当前为 {enabled_raw!r}")

    wake_target = _parse_hhmm(raw.get("wake_target"), "wake_target", DEFAULT_WAKE_TARGET)
    sleep_target = _parse_hhmm(raw.get("sleep_target"), "sleep_target", DEFAULT_SLEEP_TARGET)

    max_len_raw = raw.get("max_message_length", DEFAULT_MAX_MESSAGE_LENGTH)
    if isinstance(max_len_raw, bool) or not isinstance(max_len_raw, int) or max_len_raw <= 0:
        raise ValueError(f"timezone.max_message_length 须为正整数，当前为 {max_len_raw!r}")

    wake_patterns = _parse_pattern_list(
        raw.get("wake_patterns"), "wake_patterns", DEFAULT_WAKE_PATTERNS
    )
    sleep_patterns = _parse_pattern_list(
        raw.get("sleep_patterns"), "sleep_patterns", DEFAULT_SLEEP_PATTERNS
    )
    exclude_patterns = _parse_pattern_list(
        raw.get("exclude_patterns"),
        "exclude_patterns",
        DEFAULT_EXCLUDE_PATTERNS,
        allow_empty=True,
    )
    wake_templates = _parse_template_list(
        raw.get("wake_templates"), "wake_templates", DEFAULT_WAKE_TEMPLATES
    )
    sleep_templates = _parse_template_list(
        raw.get("sleep_templates"), "sleep_templates", DEFAULT_SLEEP_TEMPLATES
    )

    city_selection = raw.get("city_selection", "weighted")
    if not isinstance(city_selection, str) or city_selection not in VALID_CITY_SELECTIONS:
        raise ValueError(
            f"timezone.city_selection 须为 {sorted(VALID_CITY_SELECTIONS)} 之一，"
            f"当前为 {city_selection!r}"
        )

    return TimezoneConfig(
        enabled=enabled_raw,
        wake_target=wake_target,
        sleep_target=sleep_target,
        max_message_length=max_len_raw,
        wake_patterns=wake_patterns,
        sleep_patterns=sleep_patterns,
        exclude_patterns=exclude_patterns,
        wake_templates=wake_templates,
        sleep_templates=sleep_templates,
        city_selection=city_selection,
    )


REGION_ZH: dict[str, str] = {
    "Africa": "非洲",
    "America": "美洲",
    "Antarctica": "南极洲",
    "Arctic": "北极",
    "Asia": "亚洲",
    "Atlantic": "大西洋",
    "Australia": "澳洲",
    "Europe": "欧洲",
    "Indian": "印度洋",
    "Pacific": "太平洋",
}

TZ_PART_ZH: dict[str, str] = {
    # ── 亚洲 ──
    "Abu_Dhabi": "阿布扎比",
    "Almaty": "阿拉木图",
    "Amman": "安曼",
    "Ashgabat": "阿什哈巴德",
    "Ashkhabad": "阿什哈巴德",
    "Astana": "阿斯塔纳",
    "Atyrau": "阿特劳",
    "Baghdad": "巴格达",
    "Bahrain": "巴林",
    "Baku": "巴库",
    "Bangkok": "曼谷",
    "Barnaul": "巴尔瑙尔",
    "Beirut": "贝鲁特",
    "Bishkek": "比什凯克",
    "Brunei": "文莱",
    "Calcutta": "加尔各答",
    "Choibalsan": "乔巴山",
    "Chongqing": "重庆",
    "Chungking": "重庆",
    "Colombo": "科伦坡",
    "Damascus": "大马士革",
    "Dhaka": "达卡",
    "Dacca": "达卡",
    "Dubai": "迪拜",
    "Dushanbe": "杜尚别",
    "Gaza": "加沙",
    "Harbin": "哈尔滨",
    "Hebron": "希伯伦",
    "Ho_Chi_Minh": "胡志明市",
    "Hong_Kong": "香港",
    "Hovd": "科布多",
    "Irkutsk": "伊尔库茨克",
    "Istanbul": "伊斯坦布尔",
    "Jakarta": "雅加达",
    "Jayapura": "查亚普拉",
    "Jerusalem": "耶路撒冷",
    "Kabul": "喀布尔",
    "Kamchatka": "堪察加",
    "Karachi": "卡拉奇",
    "Kashgar": "喀什",
    "Kathmandu": "加德满都",
    "Katmandu": "加德满都",
    "Kolkata": "加尔各答",
    "Krasnoyarsk": "克拉斯诺亚尔斯克",
    "Kuala_Lumpur": "吉隆坡",
    "Kuwait": "科威特",
    "Macau": "澳门",
    "Macao": "澳门",
    "Magadan": "马加丹",
    "Makassar": "望加锡",
    "Manila": "马尼拉",
    "Muscat": "马斯喀特",
    "Nicosia": "尼科西亚",
    "Novosibirsk": "新西伯利亚",
    "Omsk": "鄂木斯克",
    "Oral": "乌拉尔",
    "Phnom_Penh": "金边",
    "Pyongyang": "平壤",
    "Qatar": "卡塔尔",
    "Rangoon": "仰光",
    "Riyadh": "利雅得",
    "Saigon": "胡志明市",
    "Sakhalin": "萨哈林",
    "Samarkand": "撒马尔罕",
    "Seoul": "首尔",
    "Shanghai": "上海",
    "Singapore": "新加坡",
    "Taipei": "台北",
    "Tashkent": "塔什干",
    "Tbilisi": "第比利斯",
    "Tehran": "德黑兰",
    "Tel_Aviv": "特拉维夫",
    "Thimphu": "廷布",
    "Thimbu": "廷布",
    "Tokyo": "东京",
    "Tomsk": "托木斯克",
    "Ujung_Pandang": "望加锡",
    "Ulaanbaatar": "乌兰巴托",
    "Ulan_Bator": "乌兰巴托",
    "Urumqi": "乌鲁木齐",
    "Vientiane": "万象",
    "Vladivostok": "符拉迪沃斯托克",
    "Yakutsk": "雅库茨克",
    "Yangon": "仰光",
    "Yekaterinburg": "叶卡捷琳堡",
    "Yerevan": "埃里温",
    # ── 欧洲 ──
    "Amsterdam": "阿姆斯特丹",
    "Andorra": "安道尔",
    "Astrakhan": "阿斯特拉罕",
    "Athens": "雅典",
    "Belgrade": "贝尔格莱德",
    "Berlin": "柏林",
    "Bratislava": "布拉迪斯拉发",
    "Brussels": "布鲁塞尔",
    "Bucharest": "布加勒斯特",
    "Budapest": "布达佩斯",
    "Chisinau": "基希讷乌",
    "Copenhagen": "哥本哈根",
    "Dublin": "都柏林",
    "Gibraltar": "直布罗陀",
    "Helsinki": "赫尔辛基",
    "Kaliningrad": "加里宁格勒",
    "Kiev": "基辅",
    "Kirov": "基洛夫",
    "Kyiv": "基辅",
    "Lisbon": "里斯本",
    "Ljubljana": "卢布尔雅那",
    "London": "伦敦",
    "Luxembourg": "卢森堡",
    "Madrid": "马德里",
    "Malta": "马耳他",
    "Minsk": "明斯克",
    "Monaco": "摩纳哥",
    "Moscow": "莫斯科",
    "Oslo": "奥斯陆",
    "Paris": "巴黎",
    "Prague": "布拉格",
    "Riga": "里加",
    "Rome": "罗马",
    "Samara": "萨马拉",
    "Sarajevo": "萨拉热窝",
    "Saratov": "萨拉托夫",
    "Simferopol": "辛菲罗波尔",
    "Skopje": "斯科普里",
    "Sofia": "索菲亚",
    "Stockholm": "斯德哥尔摩",
    "Tallinn": "塔林",
    "Tirane": "地拉那",
    "Ulyanovsk": "乌里扬诺夫斯克",
    "Vienna": "维也纳",
    "Vilnius": "维尔纽斯",
    "Volgograd": "伏尔加格勒",
    "Warsaw": "华沙",
    "Zagreb": "萨格勒布",
    "Zurich": "苏黎世",
    # ── 非洲 ──
    "Abidjan": "阿比让",
    "Accra": "阿克拉",
    "Addis_Ababa": "亚的斯亚贝巴",
    "Algiers": "阿尔及尔",
    "Cairo": "开罗",
    "Casablanca": "卡萨布兰卡",
    "Dar_es_Salaam": "达累斯萨拉姆",
    "Djibouti": "吉布提",
    "Harare": "哈拉雷",
    "Johannesburg": "约翰内斯堡",
    "Kampala": "坎帕拉",
    "Khartoum": "喀土穆",
    "Kinshasa": "金沙萨",
    "Lagos": "拉各斯",
    "Maputo": "马普托",
    "Mogadishu": "摩加迪沙",
    "Nairobi": "内罗毕",
    "Tripoli": "的黎波里",
    "Tunis": "突尼斯",
    "Windhoek": "温得和克",
    # ── 美洲 ──
    "Anchorage": "安克雷奇",
    "Argentina": "阿根廷",
    "Bogota": "波哥大",
    "Buenos_Aires": "布宜诺斯艾利斯",
    "Caracas": "加拉加斯",
    "Chicago": "芝加哥",
    "Denver": "丹佛",
    "Edmonton": "埃德蒙顿",
    "Guayaquil": "瓜亚基尔",
    "Halifax": "哈利法克斯",
    "Havana": "哈瓦那",
    "La_Paz": "拉巴斯",
    "Lima": "利马",
    "Los_Angeles": "洛杉矶",
    "Managua": "马那瓜",
    "Manaus": "马瑙斯",
    "Mexico_City": "墨西哥城",
    "Montevideo": "蒙得维的亚",
    "Montreal": "蒙特利尔",
    "New_York": "纽约",
    "Nuuk": "努克",
    "Panama": "巴拿马",
    "Phoenix": "凤凰城",
    "Puerto_Rico": "波多黎各",
    "Santiago": "圣地亚哥",
    "Santo_Domingo": "圣多明各",
    "Sao_Paulo": "圣保罗",
    "Toronto": "多伦多",
    "Vancouver": "温哥华",
    "Winnipeg": "温尼伯",
    # ── 大洋洲 / 太平洋 ──
    "Adelaide": "阿德莱德",
    "Apia": "阿皮亚",
    "Auckland": "奥克兰",
    "Brisbane": "布里斯班",
    "Darwin": "达尔文",
    "Fiji": "斐济",
    "Guam": "关岛",
    "Honolulu": "檀香山",
    "Melbourne": "墨尔本",
    "Norfolk": "诺福克岛",
    "Noumea": "努美阿",
    "Pago_Pago": "帕果帕果",
    "Perth": "珀斯",
    "Port_Moresby": "莫尔兹比港",
    "Sydney": "悉尼",
    "Tongatapu": "汤加塔布",
    # ── 大西洋 / 印度洋 ──
    "Azores": "亚速尔群岛",
    "Bermuda": "百慕大",
    "Canary": "加那利群岛",
    "Cape_Verde": "佛得角",
    "Maldives": "马尔代夫",
    "Mauritius": "毛里求斯",
    "Reunion": "留尼汪",
    "Reykjavik": "雷克雅未克",
    "South_Georgia": "南乔治亚",
    "Stanley": "斯坦利",
    # ── 南极洲 ──
    "McMurdo": "麦克默多",
    "Palmer": "帕尔默",
    # ── 子区域（用于 America/Argentina/* 等多级时区） ──
    "Indiana": "印第安纳",
    "Kentucky": "肯塔基",
    "North_Dakota": "北达科他",
    "Indianapolis": "印第安纳波利斯",
    "Knox": "诺克斯",
    "Marengo": "马伦戈",
    "Petersburg": "彼得斯堡",
    "Tell_City": "特尔城",
    "Vevay": "维韦",
    "Vincennes": "文森斯",
    "Winamac": "威纳马克",
    "Monticello": "蒙蒂塞洛",
    "Beulah": "比尤拉",
    "Center": "森特",
    "New_Salem": "新塞勒姆",
    "Catamarca": "卡塔马卡",
    "Cordoba": "科尔多瓦",
    "Jujuy": "胡胡伊",
    "La_Rioja": "拉里奥哈",
    "Mendoza": "门多萨",
    "Rio_Gallegos": "里奥加耶戈斯",
    "Salta": "萨尔塔",
    "San_Juan": "圣胡安",
    "San_Luis": "圣路易斯",
    "Tucuman": "图库曼",
    "Ushuaia": "乌斯怀亚",
}
