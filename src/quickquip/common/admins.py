"""全局管理员注册表与角色解析——权限判定的唯一真相源。

跨群只认 QQ 号，数据源 ``config/admins.toml``（TTL 节流 + mtime/size 戳
热重载）；群内角色照旧由 OneBot 事件的 ``sender.role`` 提供；私聊事件
（无 ``group_id``）恒 MEMBER。``has_admin_authority`` 为纯查询谓词；
``check_admin_authority`` 是群管理档门禁入口，全局身份越界时记审计；
``is_global_admin`` / ``check_global_admin_authority`` 严格判定全局管理员。

审计（v1 轻量口径）：注册表加载/重载生效记 ``registry_loaded``（含名单，
服务器私有日志留痕授权面变更）；门禁经全局身份越过群角色边界放行时记
``global_admin_unlock``；全局管理员执行高危管理命令时记
``global_admin_command``。群角色正常通过不记，避免噪音。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import tomllib
from enum import IntEnum
from pathlib import Path

from quickquip.common.paths import CONFIG_ADMINS_TOML
from quickquip.common.record_content import QQ

try:
    from loguru import logger as _logger
except ImportError:  # pragma: no cover - 环境兜底，与 bot_action_trace 同款
    _logger = logging.getLogger(__name__)

logger = logging.getLogger(__name__)

_RELOAD_TTL_S = 5.0
_ADMIN_TRACE_MARK = "ADMIN_TRACE"
_GROUP_ADMIN_ROLES = ("admin", "owner")


def _emit_admin_trace(payload: dict) -> None:
    _logger.info(
        f"{_ADMIN_TRACE_MARK} {json.dumps(payload, ensure_ascii=False, sort_keys=True)}"
    )


def _sender_role(event) -> str | None:
    sender = getattr(event, "sender", None)
    return getattr(sender, "role", None) if sender is not None else None


class ActorRole(IntEnum):
    """有序角色。

    群管理档门禁请使用 :func:`has_admin_authority`（内含全局身份起效的
    审计）；直接比较 ``actor_role(event) >= ...`` 留给未来的更高档门禁，
    那些门禁需自带各自的审计口径。
    """

    MEMBER = 0
    GROUP_ADMIN = 1
    GROUP_OWNER = 2
    GLOBAL_ADMIN = 3


def parse_actor_role(
    value: str | ActorRole | None,
    *,
    default: ActorRole = ActorRole.MEMBER,
) -> ActorRole:
    """将角色字符串或枚举解析为 :class:`ActorRole`，无法识别时回退 ``default``。"""
    if isinstance(value, ActorRole):
        return value
    if not value:
        return default
    raw = str(value).strip().upper()
    aliases = {
        "MEMBER": ActorRole.MEMBER,
        "GROUP_ADMIN": ActorRole.GROUP_ADMIN,
        "ADMIN": ActorRole.GROUP_ADMIN,
        "GROUP_OWNER": ActorRole.GROUP_OWNER,
        "OWNER": ActorRole.GROUP_OWNER,
        "GLOBAL_ADMIN": ActorRole.GLOBAL_ADMIN,
    }
    return aliases.get(raw, default)


def can_mutate_sticky_item(
    *,
    actor_user_id: str,
    actor_role: ActorRole,
    owner_user_id: str,
    origin_role: str,
    legacy_min_role: ActorRole = ActorRole.GROUP_ADMIN,
    origin: str = "",
) -> bool:
    """共享粘滞位授权判定：防止低权限角色覆写或删除高权限/他人的持久化对象。

    规则：
    - ``origin == "web"`` 或 ``origin_role == GLOBAL_ADMIN``：仅 ``GLOBAL_ADMIN`` 可改删；
    - 无归属且来源角色未知的历史条目：按 ``legacy_min_role``（默认 ``GROUP_ADMIN``）保护；
    - ``GROUP_ADMIN+`` 可改删不高于自身角色档位的条目；
    - ``MEMBER`` 仅可改删自己创建且来源角色为 ``MEMBER``、非 Web 来源的条目。
    """
    parsed_origin = parse_actor_role(origin_role, default=ActorRole.MEMBER)
    if origin == "web" or parsed_origin == ActorRole.GLOBAL_ADMIN:
        target_role = ActorRole.GLOBAL_ADMIN
    elif not owner_user_id and origin_role in ("", "unknown"):
        target_role = legacy_min_role
    else:
        target_role = parsed_origin
    if actor_role >= max(ActorRole.GROUP_ADMIN, target_role):
        return True
    if actor_role == ActorRole.MEMBER:
        return (
            bool(owner_user_id)
            and str(actor_user_id) == str(owner_user_id)
            and target_role == ActorRole.MEMBER
            and origin != "web"
        )
    return False


class AdminRegistry:
    """``config/admins.toml`` 的进程内缓存。

    调用节流（约 5s TTL）+ 文件 mtime/size 戳变更才重读；文件缺失与空表
    为合法的关闭态（清空并记 ``registry_loaded`` 留痕），解析失败保留上次
    有效名单。
    """

    def __init__(self, path: Path | str = CONFIG_ADMINS_TOML, clock=time.monotonic):
        self.path = Path(path)
        self._clock = clock
        self._lock = threading.RLock()
        self._admins: frozenset[str] = frozenset()
        self._last_check = float("-inf")
        self._stamp: tuple[int, int] | None = None
        self._failure_key: tuple | None = None

    def contains(self, qq: str) -> bool:
        return str(qq) in self.snapshot()

    def snapshot(self) -> frozenset[str]:
        self._maybe_reload()
        with self._lock:
            return self._admins

    def _maybe_reload(self) -> None:
        now = self._clock()
        if now - self._last_check < _RELOAD_TTL_S:
            return
        with self._lock:
            if now - self._last_check < _RELOAD_TTL_S:
                return
            self._last_check = now
            try:
                stat = self.path.stat()
            except FileNotFoundError:
                stamp = None
            except OSError as exc:
                self._note_failure(("unstatable",), exc, "状态读取失败")
                return
            else:
                stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp == self._stamp:
                return
            if stamp is None:
                admins = frozenset()
            else:
                try:
                    admins = self._parse()
                except Exception as exc:
                    self._note_failure(stamp, exc, "解析失败")
                    return
            self._admins = admins
            self._stamp = stamp
            self._failure_key = None
            _emit_admin_trace(
                {
                    "kind": "registry_loaded",
                    "count": len(admins),
                    "admins": sorted(admins),
                }
            )

    def _note_failure(self, key: tuple, exc: Exception, action: str) -> None:
        """同一失败形态只在首次记全栈 traceback，持续失败降为 warning。"""
        if key != self._failure_key:
            logger.exception("全局管理员配置%s，保留上次名单：%s", action, self.path)
        else:
            logger.warning("全局管理员配置%s（持续），保留上次名单：%s", action, self.path)
        self._failure_key = key

    def _parse(self) -> frozenset[str]:
        """解析注册表；坏文档抛异常由调用方保旧名单。"""
        raw = tomllib.loads(self.path.read_text(encoding="utf-8"))
        entries = raw.get("global_admins", [])
        if not isinstance(entries, list):
            raise ValueError("global_admins 须为字符串列表")
        valid: set[str] = set()
        for entry in entries:
            qq = str(entry).strip()
            if not QQ.fullmatch(qq):
                logger.warning("全局管理员条目非法（须为 QQ 号数字），已跳过：%r", entry)
                continue
            valid.add(qq)
        return frozenset(valid)


_registry_instance: AdminRegistry | None = None
_registry_module_lock = threading.Lock()


def _registry() -> AdminRegistry:
    global _registry_instance
    with _registry_module_lock:
        if _registry_instance is None:
            _registry_instance = AdminRegistry()
        return _registry_instance


def configure(path: Path | str) -> AdminRegistry:
    """替换默认注册表（测试注入与显式重置入口）。"""
    global _registry_instance
    with _registry_module_lock:
        _registry_instance = AdminRegistry(Path(path))
        return _registry_instance


def reset() -> None:
    """丢弃默认注册表缓存（测试隔离用；下次访问按生产路径重建）。"""
    global _registry_instance
    with _registry_module_lock:
        _registry_instance = None


def get_global_admin_qqs() -> frozenset[str]:
    """公开只读快照：返回当前全局管理员 QQ 号集合。"""
    return _registry().snapshot()


def actor_role(event) -> ActorRole:
    """解析事件发起者的角色；先查全局注册表（双身份归 GLOBAL_ADMIN）。

    注册表命中仅对群聊事件生效（``group_id`` 缺失的私聊恒 MEMBER，
    与「私聊不放行」的 v1 语义一致）。
    """
    uid = str(getattr(event, "user_id", "") or "")
    if (
        uid
        and getattr(event, "group_id", None) is not None
        and uid in _registry().snapshot()
    ):
        return ActorRole.GLOBAL_ADMIN
    role = _sender_role(event)
    if role == "owner":
        return ActorRole.GROUP_OWNER
    if role == "admin":
        return ActorRole.GROUP_ADMIN
    return ActorRole.MEMBER


def message_actor_role(event) -> ActorRole:
    """用于消息元数据的角色，私聊也识别全局管理员；不改变命令权限。"""
    uid = str(getattr(event, "user_id", "") or "")
    if uid and uid in _registry().snapshot():
        return ActorRole.GLOBAL_ADMIN
    return actor_role(event)


def is_global_admin(event) -> bool:
    """纯查询谓词：发起者是否在全局管理员注册表中（群聊与私聊均生效）。"""
    uid = str(getattr(event, "user_id", "") or "")
    return bool(uid and uid in _registry().snapshot())


def check_global_admin_authority(event, *, command: str = "") -> bool:
    """全局管理员门禁入口：群聊与私聊均严格要求命中注册表，放行时记审计。"""
    if not is_global_admin(event):
        return False
    group_id = getattr(event, "group_id", None)
    is_private = group_id is None
    _emit_admin_trace(
        {
            "kind": "global_admin_command",
            "user_id": str(getattr(event, "user_id", "") or ""),
            "chat_type": "private" if is_private else "group",
            "group_id": None if is_private else str(group_id),
            "command": command,
            "ts": time.time(),
        }
    )
    return True


def has_admin_authority(event) -> bool:
    """纯查询谓词：管理员及以上（群主/群管/全局管理员），无副作用。"""
    return actor_role(event) >= ActorRole.GROUP_ADMIN


def check_admin_authority(event) -> bool:
    """门禁入口：结论与 :func:`has_admin_authority` 一致，全局身份越过
    群角色边界放行时记 ``global_admin_unlock`` 审计。"""
    role = actor_role(event)
    if role >= ActorRole.GLOBAL_ADMIN:
        _audit_global_unlock(event)
        return True
    return role >= ActorRole.GROUP_ADMIN


def _audit_global_unlock(event) -> None:
    """全局身份实际起效才记：群角色本就足够时全局身份没有越过边界。"""
    if _sender_role(event) in _GROUP_ADMIN_ROLES:
        return
    _emit_admin_trace(
        {
            "kind": "global_admin_unlock",
            "user_id": str(getattr(event, "user_id", "") or ""),
            "group_id": str(getattr(event, "group_id", "") or ""),
            "ts": time.time(),
        }
    )
