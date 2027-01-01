from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from quickquip.llm.identity import IdentityIndex
from quickquip.app.identities import (
    bind_profile_backends as _bind_profile_backends,
    close_identity_backends as _close_identity_backends,
    identities as _record_identities,
)
from quickquip.llm.service import get_llm_service
from quickquip.llm.usage import drain_usage_tasks
from quickquip.llm.usage_store import usage_store
from quickquip.common.event_utils import (  # noqa: F401 — re-exported for adapter layer
    get_sender_name as get_sender_name,
    is_admin as is_admin,
    is_self_message as is_self_message,
    strip_command_name as strip_command_name,
)
from quickquip.chat import config as chat_config
from quickquip.chat import context_rules as context_rules_module
from quickquip.chat import rule_switch as rule_switch_module
from quickquip.chat import text_rules as text_rules_module
from quickquip.chat import timezone_reply as timezone_reply_module
from quickquip.chat.chain_game import ChainGameDef, ChainGameManager
from quickquip.games import (
    BlackjackGame,
    GameEconomyStore,
    GameRegistry,
    NiuNiuStore,
    NumberBombGame,
    RussianRouletteGame,
    game_scores,
)

from quickquip.games.config import load_games_config
from quickquip.chat.good_girl_chain import GoodGirlChainManager
from quickquip.chat.message_stats import GroupStatsTracker
from quickquip.chat.repeat_detector import GroupRepeatDetector, RepeatAction
from quickquip.chat.rule_switch import GroupRuleSwitch
from quickquip.chat.reply_probability import PROBABILITY_CHECKED, roll_reply
from quickquip.chat.text_rules import match_text_rule
from quickquip.chat.timezone_reply import (  # noqa: F401 — re-exported for plugin shim
    build_timezone_reply as build_timezone_reply,
    detect_kind as detect_kind,
)
from quickquip.chat.config import (
    BEIJING_TIMEZONE,
    CHAIN_GAME_CONFIGS,
    RATE_LIMIT_RULES,
    RATE_LIMIT_WINDOW_SECONDS,
    RECENT_CONTEXT_TTL_SECONDS,
)
from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.chat.daily_summary import (
    DailySummaryEnabledGroups,
    DailySummaryStore,
)
from quickquip.chat.daily_briefing import DailyBriefingEnabledGroups
from quickquip.chat.period_report import (
    PERIOD_MONTHLY,
    PERIOD_WEEKLY,
    PeriodReportEnabledGroups,
    PeriodReportStore,
)
from quickquip.chat.context_rules import match_context_rule
from quickquip.sts.config import CARD_LE_RATE_LIMIT_KEY, CARD_LE_RULE_NAME
from quickquip.sts.formulas.card_le.passive import match_card_le, matches_card_le_pattern
from quickquip.chat.awakening import (
    get_config as _get_awakening_config,
    get_state as _get_awakening_state,
    reload_config as _reload_awakening_config,
)
from quickquip.chat.offline_messages import OfflineMessageStore
from quickquip.chat.group_quotes import GroupQuoteStore
from quickquip.common import sensitive_filter as _sensitive_filter
from quickquip.common.admins import get_global_admin_qqs
from quickquip.common.message_deduper import RecentMessageDeduper
from quickquip.common.paths import (
    CONFIG_GAMES_TOML,
    DATA_DIR,
    LLM_ABOUT_DIR,
    MEMBER_PROFILES_DB_PATH,
    OFFLINE_MESSAGES_DB_PATH,
    PERIOD_REPORTS_DB_PATH,
    QUOTES_DB_PATH,
    RULE_SWITCH_JSON_PATH,
    STATS_JSON_PATH,
    STICKERS_DB_PATH,
    STICKERS_DIR,
    WEEKLY_REPORT_GROUPS_PATH,
    MONTHLY_REPORT_GROUPS_PATH,
)
from quickquip.common.rate_limit import KeyedRateLimiter
from quickquip.common.recent_message_buffer import RecentMessageBuffer
from quickquip.profiles.migration import has_legacy_files, migrate_legacy_llm_about
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore
from quickquip.stickers.curator import StickerCurator
from quickquip.stickers.service import StickerService
from quickquip.stickers.store import StickerStore
from quickquip.tieba.service import TiebaService


class _LazyStoreProxy:
    """Delay SQLite-backed store creation until the first real use."""

    def __init__(self, factory):
        import threading

        self._factory = factory
        self._store = None
        self._lock = threading.Lock()

    def _get_store(self):
        if self._store is None:
            with self._lock:
                if self._store is None:
                    self._store = self._factory()
        return self._store

    def __getattr__(self, name):
        return getattr(self._get_store(), name)

    def close(self) -> None:
        with self._lock:
            store = self._store
        if store is not None:
            store.close()


STATS_PATH = STATS_JSON_PATH
RULE_SWITCH_PATH = RULE_SWITCH_JSON_PATH
OFFLINE_MESSAGES_PATH = OFFLINE_MESSAGES_DB_PATH
QUOTES_PATH = QUOTES_DB_PATH

rate_limiter = KeyedRateLimiter(
    rule_limits=RATE_LIMIT_RULES,
    window_seconds=RATE_LIMIT_WINDOW_SECONDS,
)
repeat_detector = GroupRepeatDetector()
good_girl_chain = GoodGirlChainManager()
custom_chain_games = ChainGameManager([ChainGameDef.from_dict(d) for d in CHAIN_GAME_CONFIGS])
stats_tracker = GroupStatsTracker()
rule_switch = GroupRuleSwitch()
recent_messages = RecentMessageBuffer(
    max_messages_per_group=20, ttl_seconds=RECENT_CONTEXT_TTL_SECONDS
)
message_deduper = RecentMessageDeduper()
awakening_state = _get_awakening_state()

# 聊天归档（1.15.2 A 线）：唯一消息归档源，日报/词云/简报/周月报共用；
# 全群 always-on，永不删除（详见 quickquip.chat.archive 模块契约）。
chat_archive = ChatArchive()
# #72：归档之上的同群只读查询门面，LLM 群历史工具经此访问（默认关闭，
# 群级开关存 llm.db group_history_flags）。
group_history_service = HistoryQueryService(chat_archive)
daily_store = DailySummaryStore()
daily_enabled_groups = DailySummaryEnabledGroups()
daily_briefing_enabled_groups = DailyBriefingEnabledGroups()
# 群周报 / 群月报（数据源复用 chat_archive，独立 store 与 enabled 集合）
period_store = PeriodReportStore(PERIOD_REPORTS_DB_PATH)
weekly_enabled_groups = PeriodReportEnabledGroups(PERIOD_WEEKLY, WEEKLY_REPORT_GROUPS_PATH)
monthly_enabled_groups = PeriodReportEnabledGroups(PERIOD_MONTHLY, MONTHLY_REPORT_GROUPS_PATH)
offline_message_store = _LazyStoreProxy(
    lambda: OfflineMessageStore(OFFLINE_MESSAGES_PATH),
)
group_quote_store = _LazyStoreProxy(
    lambda: GroupQuoteStore(QUOTES_PATH),
)
sticker_store = _LazyStoreProxy(
    lambda: StickerStore(STICKERS_DB_PATH, STICKERS_DIR),
)
sticker_service = StickerService(sticker_store)
profile_store = _LazyStoreProxy(
    lambda: ProfileStore(MEMBER_PROFILES_DB_PATH),
)


class _AppRecallChecker:
    """群聊联合 LLMService 内存墓碑与 ChatArchive.is_recalled；私聊查内存墓碑。"""

    def is_recalled(self, scope_key: str, message_id: str) -> bool:
        if not scope_key or not message_id:
            return False
        try:
            svc = get_llm_service()
            if svc._is_message_recalled(scope_key, message_id):
                return True
        except Exception:
            pass
        if not scope_key.startswith("private:"):
            try:
                if chat_archive.is_recalled(scope_key, message_id):
                    return True
            except Exception:
                pass
        return False


_AppStickerRecallChecker = _AppRecallChecker


class _AppObservedQQChecker:
    """Ring-2 本群实证 QQ 核验器：联合 stats_tracker 与 chat_archive。"""

    def is_qq_observed_in_group(self, group_id: str, qq_id: str) -> bool:
        gid = str(group_id or "").strip()
        qq = str(qq_id or "").strip()
        if not gid or not qq or gid.startswith("private:"):
            return False
        try:
            group_stats = stats_tracker.get_stats(gid)
            if group_stats is not None:
                if qq in getattr(group_stats, "user_messages", {}):
                    return True
                if qq in getattr(group_stats, "user_names", {}):
                    return True
        except Exception:
            pass
        try:
            if chat_archive.has_observed_user(gid, qq):
                return True
        except Exception:
            pass
        return False


sticker_recall_checker = _AppRecallChecker()
profile_recall_checker = sticker_recall_checker
profile_observed_qq_checker = _AppObservedQQChecker()


def _profile_store_ready() -> bool:
    return profile_store._store is not None or MEMBER_PROFILES_DB_PATH.is_file()


def _cached_bot_self_id() -> str:
    if not _profile_store_ready():
        return ""
    try:
        return profile_store.get_bot_self_id()
    except Exception:
        return ""


def _cached_group_owners(group_id: str) -> set[str]:
    if not _profile_store_ready():
        return set()
    try:
        owners, _ = profile_store.get_group_roles(group_id)
        return owners
    except Exception:
        return set()


def _cached_group_admins(group_id: str) -> set[str]:
    if not _profile_store_ready():
        return set()
    try:
        _, admins = profile_store.get_group_roles(group_id)
        return admins
    except Exception:
        return set()


profile_service = ProfileService(
    profile_store,
    recall_checker=profile_recall_checker,
    observed_qq_checker=profile_observed_qq_checker,
    bot_self_id_provider=_cached_bot_self_id,
    global_admins_provider=get_global_admin_qqs,
    group_owner_provider=_cached_group_owners,
    group_admin_provider=_cached_group_admins,
)
auto_dream_service = None
auto_dream_scheduler = None
sticker_curator = StickerCurator(
    sticker_service,
    get_config=lambda: get_llm_service().config.stickers,
    recall_checker=sticker_recall_checker,
)

games_config = load_games_config(CONFIG_GAMES_TOML)

game_registry = GameRegistry(max_sessions=1024)
game_registry.register(NumberBombGame(config=games_config.number_bomb))
game_economy = GameEconomyStore(config=games_config.economy)
game_registry.register(BlackjackGame(economy=game_economy, config=games_config.blackjack))
game_registry.register(
    RussianRouletteGame(economy=game_economy, config=games_config.russian_roulette)
)
niuniu_store = NiuNiuStore(config=games_config.niuniu)

# 贴吧服务：构造不做磁盘 IO，帖子池由 startup()/web 装配显式 load()
tieba_service = TiebaService()

DATA_DIR.mkdir(exist_ok=True)
stats_tracker.load(STATS_PATH)
_record_identities.names_provider = lambda gid: getattr(
    stats_tracker.get_stats(gid), "user_names", {}
)
_bind_profile_backends()
rule_switch.load(RULE_SWITCH_PATH)
_llm_bindings_done = False
_profiles_initialized = False


def ensure_profiles_initialized(
    *,
    db_path=None,
    llm_about_dir=None,
) -> None:
    """Lazily bind profile backends and run idempotent first-boot migration when legacy files exist.

    Never called at import time and never creates ``member_profiles.db`` when neither the DB
    nor legacy ``llm_about/`` files exist (preventing test-path pollution).
    """
    global _profiles_initialized
    if _profiles_initialized and db_path is None and llm_about_dir is None:
        _bind_profile_backends()
        return
    target_db = MEMBER_PROFILES_DB_PATH if db_path is None else db_path
    target_about = LLM_ABOUT_DIR if llm_about_dir is None else llm_about_dir
    _bind_profile_backends(db_path)
    if has_legacy_files(target_about):
        target_store = None
        try:
            target_store = (
                profile_store._get_store()
                if db_path is None
                else ProfileStore(target_db)
            )
            migrate_legacy_llm_about(target_store, target_about, dry_run=False)
        except Exception:
            logger.exception("profiles: 首启幂等迁移失败，已降级保留既有身份加载")
        finally:
            if db_path is not None and target_store is not None:
                target_store.close()
    if db_path is None and llm_about_dir is None:
        _profiles_initialized = True


def _ensure_llm_bindings() -> None:
    """Wire the pipeline singletons into LLMService once, lazily.

    Called at the top of every adapter entry point that needs llm_service,
    so bindings are guaranteed to be in place before first use but never
    executed at import time.
    """
    global _llm_bindings_done
    if _llm_bindings_done:
        return
    ensure_profiles_initialized()
    svc = get_llm_service()
    svc.bind_group_stats_tracker(stats_tracker)
    svc.bind_rule_switch(rule_switch)
    svc.bind_recent_message_buffer(recent_messages)
    svc.bind_group_history(group_history_service)
    svc.bind_group_quote_store(group_quote_store)
    from quickquip.llm.sticker_vlm import LLMStickerVlmJudge

    sticker_curator.set_vlm_judge(LLMStickerVlmJudge(lambda: get_llm_service().config))
    svc.bind_stickers(
        sticker_service,
        recall_checker=sticker_recall_checker,
        collect_rate_limiter=lambda scope_key, uid: rate_limiter.check_and_allow(
            "sticker_collect", uid, group_id=scope_key
        ),
    )
    svc.bind_profiles(
        profile_service,
        recall_checker=profile_recall_checker,
        write_rate_limiter=lambda scope_key, uid: rate_limiter.check_and_allow(
            "member_profile_write", uid, group_id=scope_key
        ),
    )
    global auto_dream_service, auto_dream_scheduler
    from quickquip.llm.auto_dream import AutoDreamScheduler, AutoDreamService

    if auto_dream_service is None:
        auto_dream_service = AutoDreamService(
            get_config=lambda: get_llm_service().config,
            get_store=lambda: get_llm_service().store,
            chat_archive=chat_archive,
            history_query=group_history_service,
            subagent_runner=svc.subagent_runner,
            get_profile_service=lambda: profile_service,
            get_memory_enabled=lambda gid: bool(
                get_llm_service().get_group_settings(gid, chat_type="group").memory_enabled
            ),
            get_identity_index=lambda gid: get_llm_service().group_identities(gid),
            recall_checker=profile_recall_checker,
        )
    if auto_dream_scheduler is None:
        auto_dream_scheduler = AutoDreamScheduler(auto_dream_service)
    svc.bind_auto_dream(auto_dream_service, auto_dream_scheduler)
    _llm_bindings_done = True


logger = logging.getLogger(__name__)


def get_sender_identity_sources(
    group_id: int | str,
) -> tuple[dict[str, str] | None, IdentityIndex | None]:
    """Return shared group identity sources without starting the LLM runtime."""
    from quickquip.app.identities import bind_profile_backends, identities

    bind_profile_backends()
    identities.names_provider = lambda gid: getattr(stats_tracker.get_stats(gid), "user_names", {})
    snapshot = identities.snapshot(group_id)
    return snapshot.names, snapshot.index


def record_chat_message(
    group_id: int | str,
    user_id: int | str,
    sender_name: str,
    rendered_text: str,
    message_id: int | str | None = None,
    image_urls: list[str] | None = None,
) -> None:
    """归档一条群消息：全群 always-on，不再按 feature 开关门控。"""
    chat_archive.record(
        group_id, sender_name, rendered_text,
        user_id=user_id, message_id=message_id, image_urls=image_urls,
    )


def record_group_recall(group_id: int | str, message_id: int | str) -> None:
    """群撤回旁表记录（#72）：历史查询按此屏蔽已撤回消息的正文。

    撤回可先于归档行写入；无 message_id 的旧回灌行无法关联撤回，属
    已知限制。失败只记日志（旁表缺失时查询侧按未撤回处理）。
    """
    chat_archive.record_recall(group_id, message_id)


def save_all() -> None:
    stats_tracker.save(STATS_PATH)


async def close_persistent_stores(*, drain_timeout: float = 2.0) -> None:
    """关停收尾：先有界排空在途 fire-and-forget 计量任务，再关闭各持久化 store。"""
    await drain_usage_tasks(timeout=drain_timeout)
    offline_message_store.close()
    group_quote_store.close()
    sticker_store.close()
    profile_store.close()
    _close_identity_backends()
    usage_store.close()


def reload_chat_rules_pipeline() -> dict[str, int]:
    """Reload chat_rules.toml and rebuild every derived cache atomically.

    Validates TOML and all regexes/schemas before touching any live rule container.
    Raises ``ChatRulesValidationError`` on invalid config while keeping previous
    rules intact.
    """
    chat_config.reload_chat_rules(strict=True)
    text_rules_module.recompile_patterns()
    context_rules_module.recompile_patterns()
    timezone_reply_module.recompile_patterns()
    rule_switch_module.rebuild_switchable_rules()
    rate_limiter.reload_rules(chat_config.RATE_LIMIT_RULES)
    custom_chain_games.replace_defs(
        [ChainGameDef.from_dict(d) for d in chat_config.CHAIN_GAME_CONFIGS]
    )
    _reload_awakening_config()
    return {
        "text_rules": len(chat_config.TEXT_REPLY_RULES),
        "context_rules": len(chat_config.CONTEXT_REPLY_RULES),
        "chain_games": len(chat_config.CHAIN_GAME_CONFIGS),
        "rate_limit_rules": len(chat_config.RATE_LIMIT_RULES),
        "timezone_enabled": 1 if chat_config.TIMEZONE_CONFIG.enabled else 0,
        "awakening_config_error": 1 if _get_awakening_config().load_error else 0,
    }


def resolve_repeat_reply(
    text: str,
    user_id: int | str,
    group_id: int | str | None,
    repeat_fingerprint: str | None = None,
    *,
    is_enabled=None,
):
    if group_id is None:
        return None
    result = repeat_detector.process(
        group_id=group_id,
        user_id=user_id,
        text=repeat_fingerprint if repeat_fingerprint is not None else text,
    )
    if result is None:
        return None
    if is_enabled is not None and not is_enabled(result.get("rule_name", "")):
        return None
    action = result.get("repeat_action")
    if action == RepeatAction.COPY_ORIGINAL:
        result["reply"] = text
        if _sensitive_filter.scan_and_log(
            text, channel="repeat_output", scope=str(group_id)
        ).blocked:
            return None
    elif action == RepeatAction.TRIM_LAST:
        trimmed = text[:-1]
        result["reply"] = trimmed
        if _sensitive_filter.scan_and_log(
            trimmed, channel="repeat_output", scope=str(group_id)
        ).blocked:
            return None
        # Check full projected text unconditionally so trailing whitespace or
        # rich segments trimmed by the adapter cannot expose a blocked word.
        full_scan = _sensitive_filter.get_filter().scan(text)
        if full_scan.blocked:
            _sensitive_filter.log_hits("repeat_output", str(group_id), full_scan)
            return None
    return result


def resolve_good_girl_chain_reply(
    text: str,
    group_id: int | str | None,
):
    if group_id is None:
        return None
    return good_girl_chain.process(group_id=group_id, text=text)


async def resolve_reply(
    text: str,
    user_id: int | str,
    sender_name: str = "这位朋友",
    group_id: int | str | None = None,
    now: datetime | None = None,
    recent_context: list[dict[str, str]] | None = None,
    repeat_fingerprint: str | None = None,
):
    """_resolve_reply_chain 的概率闸口：所有自动回复在返回前掷一次桶级概率。

    匹配器内部已按规则级概率掷过骰的结果带 PROBABILITY_CHECKED 标记，
    这里只兜底其余路径（复读、链游戏、内置游戏、时区等）。
    """
    result = await _resolve_reply_chain(
        text,
        user_id=user_id,
        sender_name=sender_name,
        group_id=group_id,
        now=now,
        recent_context=recent_context,
        repeat_fingerprint=repeat_fingerprint,
    )
    if not result or result.get(PROBABILITY_CHECKED):
        return result
    exit_key = str(result.get("rate_limit_key") or result.get("rule_name", ""))
    if not roll_reply(
        exit_key,
        identity=str(result.get("rule_name") or exit_key),
        group_id=group_id,
    ):
        return None
    return result


async def _resolve_reply_chain(
    text: str,
    user_id: int | str,
    sender_name: str = "这位朋友",
    group_id: int | str | None = None,
    now: datetime | None = None,
    recent_context: list[dict[str, str]] | None = None,
    repeat_fingerprint: str | None = None,
):
    repeat_reply = resolve_repeat_reply(
        text=text,
        user_id=user_id,
        group_id=group_id,
        repeat_fingerprint=repeat_fingerprint,
        is_enabled=(
            (lambda rule_name: rule_switch.is_enabled(group_id, rule_name))
            if group_id is not None
            else None
        ),
    )
    if repeat_reply:
        return repeat_reply

    good_girl_reply = resolve_good_girl_chain_reply(text=text, group_id=group_id)
    if good_girl_reply:
        rule_name = good_girl_reply.get("rule_name", "")
        if group_id is None or rule_switch.is_enabled(group_id, rule_name):
            return good_girl_reply

    if group_id is not None:
        chain_game_reply = custom_chain_games.process(group_id=group_id, text=text)
        if chain_game_reply:
            rule_name = chain_game_reply.get("rule_name", "")
            if rule_switch.is_enabled(group_id, rule_name):
                return chain_game_reply

    if group_id is not None:
        game_reply = game_registry.process(
            group_id=str(group_id),
            user_id=str(user_id),
            text=text,
        )
        if game_reply:
            # Record win if the game result has both an @mention target and a game name
            if game_reply.get("at_user_id") and game_reply.get("game_name"):
                game_scores.record_win(
                    str(group_id),
                    str(game_reply["at_user_id"]),
                    game_reply["game_name"],
                )
            rule_name = game_reply.get("rule_name", "")
            if rule_switch.is_enabled(group_id, rule_name):
                return game_reply

    now_cst = now or datetime.now(ZoneInfo(BEIJING_TIMEZONE))
    group_enabled = (
        (lambda rule_name: rule_switch.is_enabled(group_id, rule_name))
        if group_id is not None
        else None
    )

    special_reply = match_text_rule(
        text=text,
        user_id=user_id,
        sender_name=sender_name,
        now=now_cst,
        group_id=group_id,
        is_enabled=group_enabled,
    )
    if special_reply:
        return special_reply

    if recent_context and group_id is not None:
        ctx_reply = await match_context_rule(
            text=text,
            user_id=user_id,
            sender_name=sender_name,
            recent_messages=recent_context,
            now=now_cst,
            llm_service=get_llm_service(),
            group_id=group_id,
            is_enabled=group_enabled,
        )
        if ctx_reply:
            return ctx_reply

    tz_reply = build_timezone_reply(text, sender_name=sender_name, now=now_cst)
    if tz_reply:
        rule_name = tz_reply.get("rule_name", "")
        if group_id is None or rule_switch.is_enabled(group_id, rule_name):
            return tz_reply

    # STS「xxx了」置于链尾：广覆盖的梗规则，不得抢占时区（起床了/睡醒了）等具体规则
    # 概率掷骰放在「X了」正则快筛之后、LLM 判定之前：非候选消息不消耗掷骰状态，
    # 未掷中时连判定成本也不花费
    if (
        group_id is not None
        and matches_card_le_pattern(text) is not None
        and rule_switch.is_enabled(group_id, CARD_LE_RULE_NAME)
        and rate_limiter.can_allow(CARD_LE_RATE_LIMIT_KEY, user_id, group_id=group_id)
        and roll_reply(
            CARD_LE_RATE_LIMIT_KEY, identity=CARD_LE_RULE_NAME, group_id=group_id
        )
    ):
        sts_reply = await match_card_le(
            text=text,
            llm_service=get_llm_service(),
            group_id=group_id,
        )
        if sts_reply:
            sts_reply[PROBABILITY_CHECKED] = True
            return sts_reply

    return None


async def build_reply(
    text: str,
    user_id: int | str,
    sender_name: str = "这位朋友",
    group_id: int | str | None = None,
    now: datetime | None = None,
    recent_context: list[dict[str, str]] | None = None,
):
    result = await resolve_reply(
        text,
        user_id=user_id,
        sender_name=sender_name,
        group_id=group_id,
        now=now,
        recent_context=recent_context,
    )
    if not result:
        return None
    return result["reply"]
