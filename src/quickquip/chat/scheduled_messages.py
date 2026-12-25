"""群聊定时消息任务的 JSON 持久化与校验。

存储不变量与 ``quickquip.common.opt_in_groups`` 一致：
FileLock 互斥、锁内重读合并、tmp+replace 原子落盘——bot 进程（命令 / LLM 工具路径）
与 Web Admin 进程交叉写入不丢更新。

本模块不得 import nonebot 或 message_pipeline：Web Admin 进程也直接使用本模块。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from filelock import FileLock

from quickquip.common.config_writes import configuration_write
from quickquip.common.constants import BEIJING_TIMEZONE
from quickquip.common.fs_durability import durable_write, sync_directory
from quickquip.common.opt_in_groups import normalize_digit_group_id
from quickquip.common.paths import SCHEDULED_MESSAGES_JSON_PATH

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 500
VALID_ORIGINS = ("command", "llm", "web")
VALID_KINDS = ("text", "llm")

_CRON_FIELD_RE = re.compile(r"^[\d*,/\-]+$")


def validate_cron(cron_expr: str) -> None:
    """校验 5 段式 cron 表达式，非法时抛 ValueError。

    优先用 APScheduler 的 CronTrigger 做真实校验（apscheduler 不依赖 nonebot
    运行态，Web Admin 进程可安全 import）；不可用时退化为字段数与字符集检查。
    """
    expr = (cron_expr or "").strip()
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron 表达式必须是 5 段（分 时 日 月 周）：{cron_expr!r}")
    try:
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        for part in parts:
            if not _CRON_FIELD_RE.match(part):
                raise ValueError(f"cron 字段含非法字符：{part!r}")
        return
    try:
        CronTrigger.from_crontab(expr)
    except (ValueError, KeyError) as exc:
        raise ValueError(f"非法 cron 表达式 {cron_expr!r}: {exc}") from exc


_INT_FIELD_RE = re.compile(r"^\d+$")


def parse_run_at(raw: str) -> datetime:
    """解析一次性任务的定点触发时间（ISO 8601，缺省按北京时间 Asia/Shanghai）。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("run_at 不能为空")
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(BEIJING_TIMEZONE)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"非法触发时间格式 {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    return dt.replace(second=0, microsecond=0)


def normalize_run_at(raw: str | None) -> str:
    """归一化 run_at 为北京时间 ISO 字符串；空值返回 ''。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return parse_run_at(text).isoformat(timespec="seconds")


def validate_min_cron_interval(cron_expr: str, min_seconds: int = 600) -> None:
    """校验周期 cron 任务的最小触发间隔（默认 10 分钟 / 600 秒）。"""
    validate_cron(cron_expr)
    try:
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        return
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(BEIJING_TIMEZONE)
    trigger = CronTrigger.from_crontab(cron_expr.strip(), timezone=tz)
    cursor = datetime.now(tz)
    prev = trigger.get_next_fire_time(None, cursor)
    if prev is None:
        return
    for _ in range(24):
        nxt = trigger.get_next_fire_time(prev, prev + timedelta(seconds=1))
        if nxt is None:
            return
        if (nxt - prev).total_seconds() < min_seconds:
            minutes = max(1, min_seconds // 60)
            raise ValueError(f"周期定时任务触发间隔不得小于 {minutes} 分钟")
        prev = nxt


def validate_one_off_schedule(cron_expr: str, run_at: str = "") -> None:
    """校验一次性任务（recurring=False）的首次触发时间在可预期的未来，非法时抛 ValueError。

    - 若显式提供 ``run_at``（支持跨年定点触发），校验该时刻严格晚于当前北京时间（分钟粒度）；
    - 未提供 ``run_at`` 时沿用无年份 5 段 cron 校验：钉死月/日的表达式若今年对应时刻已过，
      APScheduler 会静默等到来年才触发，此处直接拒绝。apscheduler 不可用时退化为跳过。
    """
    validate_cron(cron_expr)
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(BEIJING_TIMEZONE)
    now = datetime.now(tz)
    if (run_at or "").strip():
        target = parse_run_at(run_at)
        now_minute = now.replace(second=0, microsecond=0)
        if target <= now_minute:
            raise ValueError("一次性任务的触发时间必须在未来")
        return
    try:
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        return
    trigger = CronTrigger.from_crontab(cron_expr.strip(), timezone=tz)
    if trigger.get_next_fire_time(None, now) is None:
        raise ValueError(f"一次性任务 {cron_expr!r} 没有未来触发时间")
    parts = cron_expr.split()
    minute, hour, day, month = parts[0], parts[1], parts[2], parts[3]
    if not all(_INT_FIELD_RE.match(p) for p in (minute, hour, day, month)):
        return  # 含通配/步进时今年时刻不唯一，上面的 next-fire 检查已足够
    try:
        this_year = datetime(now.year, int(month), int(day), int(hour), int(minute), tzinfo=tz)
    except ValueError:
        return  # 如钉在 2 月 29 日而今年非闰年：next-fire 检查已确认存在未来触发
    if this_year <= now:
        raise ValueError(
            f"一次性任务的触发时间 {int(month)}月{int(day)}日 {int(hour):02d}:{int(minute):02d} "
            "在今年已过，将静默等到明年才触发；请改用未来的日期时间"
        )


def normalize_group_ids(group_ids: Any) -> list[str]:
    """归一化群号列表：去重、保持顺序、全数字校验。空列表抛 ValueError。"""
    if not isinstance(group_ids, (list, tuple)):
        raise ValueError("group_ids 必须是群号列表")
    result: list[str] = []
    for raw in group_ids:
        gid = normalize_digit_group_id(raw)
        if gid not in result:
            result.append(gid)
    if not result:
        raise ValueError("group_ids 不能为空")
    return result


def validate_message(message: Any) -> str:
    text = str(message or "").strip()
    if not text:
        raise ValueError("消息内容不能为空")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"消息内容过长（>{MAX_MESSAGE_LENGTH} 字符）")
    return text


@dataclass
class ScheduledMessage:
    id: str
    cron: str
    group_ids: list[str]
    message: str
    enabled: bool = True
    # text：message 为到点原样发送的固定文案；
    # llm：message 为喂给 LLM 的任务指令（prompt），生成结果发群。
    kind: str = "text"
    # recurring=False 为一次性任务：触发一次后自动删除。
    recurring: bool = True
    origin: str = "web"  # command | llm | web
    created_at: str = ""
    updated_at: str = ""
    # 可选的带年份定点触发时间（ISO 8601 北京时间）；仅 recurring=False 时有效（跨年一次性任务）。
    run_at: str = ""
    # 粘滞位归属元数据：创建者 QQ 与创建时有效角色名（空值表示历史条目）。
    owner_user_id: str = ""
    origin_role: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not data.get("run_at"):
            data.pop("run_at", None)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduledMessage":
        """容错反序列化：缺字段用默认值，坏条目抛 ValueError 由调用方跳过。"""
        if not isinstance(data, dict):
            raise ValueError("entry must be a dict")
        job_id = str(data.get("id") or "").strip()
        if not job_id:
            raise ValueError("entry missing id")
        cron = str(data.get("cron") or "").strip()
        validate_cron(cron)
        group_ids = normalize_group_ids(data.get("group_ids"))
        message = validate_message(data.get("message"))
        kind = str(data.get("kind") or "text")
        if kind not in VALID_KINDS:
            kind = "text"
        origin = str(data.get("origin") or "web")
        if origin not in VALID_ORIGINS:
            origin = "web"
        recurring = bool(data.get("recurring", True))
        raw_run_at = data.get("run_at")
        run_at = "" if recurring else normalize_run_at(raw_run_at)
        return cls(
            id=job_id,
            cron=cron,
            group_ids=group_ids,
            message=message,
            enabled=bool(data.get("enabled", True)),
            kind=kind,
            recurring=recurring,
            origin=origin,
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            run_at=run_at,
            owner_user_id=str(data.get("owner_user_id") or ""),
            origin_role=str(data.get("origin_role") or ""),
        )


class ScheduledMessageStore:
    """``{"jobs": [...]}`` JSON 持久化的定时消息任务存储。

    读操作每次重读磁盘（文件极小，换取跨进程实时一致）；
    写操作在 FileLock 内重读-合并-原子落盘。
    """

    def __init__(self, path: str | Path = SCHEDULED_MESSAGES_JSON_PATH,
                 *, pending_path: str | Path | None = None,
                 data_dir: str | Path | None = None) -> None:
        from quickquip.configuration.paths import StoragePaths, data_directory
        self.path = Path(path)
        managed = self.path.parent.name == "managed" and self.path.name == "scheduled_messages.json"
        paths = StoragePaths(self.path.resolve().parents[2]) if managed else None
        self.data_dir = Path(data_dir) if data_dir is not None else data_directory(
            self.path.resolve()
        )
        self.pending_path = Path(pending_path) if pending_path else (
            paths.pending if paths else self.path.with_suffix(".pending.json")
        )
        self.intent_path = (paths.schedule_transfer if paths
                            else self.path.with_suffix(".transfer.json"))

    def _lock(self) -> FileLock:
        self.intent_path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.intent_path) + ".lock")

    @staticmethod
    def _read_file(path):
        if not path.exists():
            return []
        try:
            with path.open("r", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, json.JSONDecodeError):
            logger.warning("scheduled_messages: invalid JSON in %s", path)
            return []
        if not isinstance(data, dict):
            logger.warning("scheduled_messages: expected JSON object in %s", path)
            return []
        raw_jobs = data.get("jobs", [])
        if not isinstance(raw_jobs, list):
            logger.warning("scheduled_messages: expected 'jobs' list in %s", path)
            return []
        jobs = []
        for item in raw_jobs:
            try:
                jobs.append(ScheduledMessage.from_dict(item))
            except ValueError:
                logger.warning("scheduled_messages: invalid task in %s", path)
        return jobs

    @staticmethod
    def _write_file(path, jobs):
        content = json.dumps({"jobs": jobs}, ensure_ascii=False, indent=2) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        durable_write(path, content.encode("utf-8"))

    def _clear_intent(self):
        if self.intent_path.exists():
            self.intent_path.unlink()
            sync_directory(self.intent_path.parent)

    def _recover_transfer(self):
        if not self.intent_path.exists():
            return
        try:
            content = json.loads(self.intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            logger.warning(
                "scheduled_messages: corrupt transfer intent %s, discarding",
                self.intent_path,
            )
            self._clear_intent()
            return
        if (
            not isinstance(content, dict)
            or not isinstance(content.get("recurring"), list)
            or not isinstance(content.get("pending"), list)
        ):
            logger.warning(
                "scheduled_messages: malformed transfer intent %s, discarding",
                self.intent_path,
            )
            self._clear_intent()
            return
        self._write_file(self.path, content["recurring"])
        self._write_file(self.pending_path, content["pending"])
        self._clear_intent()

    def _load_unlocked(self) -> list[ScheduledMessage]:
        self._recover_transfer()
        return self._read_file(self.path) + self._read_file(self.pending_path)

    def _save_unlocked(self, jobs: list[ScheduledMessage]) -> None:
        groups = {"recurring": [job.to_dict() for job in jobs if job.recurring],
                  "pending": [job.to_dict() for job in jobs if not job.recurring]}
        updates = []
        for path, name in ((self.path, "recurring"), (self.pending_path, "pending")):
            previous = [job.to_dict() for job in self._read_file(path)]
            if previous != groups[name]:
                updates.append((path, groups[name]))
        if len(updates) > 1:
            durable_write(self.intent_path, json.dumps(groups, ensure_ascii=False).encode("utf-8"))
        for path, content in updates:
            self._write_file(path, content)
        self._clear_intent()

    # ── Read ─────────────────────────────────────────────────────────────

    def list(self) -> list[ScheduledMessage]:
        with self._lock():
            if not self.intent_path.exists():
                return self._read_file(self.path) + self._read_file(self.pending_path)
        with configuration_write(self.data_dir), self._lock():
            return self._load_unlocked()

    def get(self, job_id: str) -> ScheduledMessage | None:
        return next((job for job in self.list() if job.id == job_id), None)

    # ── Write ────────────────────────────────────────────────────────────

    def add(
        self,
        *,
        cron: str,
        group_ids: list[str],
        message: str,
        enabled: bool = True,
        kind: str = "text",
        recurring: bool = True,
        origin: str = "web",
        run_at: str = "",
        owner_user_id: str = "",
        origin_role: str = "",
    ) -> ScheduledMessage:
        validate_cron(cron)
        normalized_run_at = "" if recurring else normalize_run_at(run_at)
        if not recurring:
            # 一次性任务的未来触发时间校验落在存储层：Web 路由、/schedule 命令、
            # LLM 工具三条写路径共用；提供 run_at 时支持跨年定点触发。
            validate_one_off_schedule(cron, normalized_run_at)
        now = datetime.now().isoformat(timespec="seconds")
        with configuration_write(self.data_dir), self._lock():
            jobs = self._load_unlocked()
            existing = {j.id for j in jobs}
            job_id = f"sm_{uuid.uuid4().hex[:8]}"
            while job_id in existing:
                job_id = f"sm_{uuid.uuid4().hex[:8]}"
            job = ScheduledMessage(
                id=job_id,
                cron=cron.strip(),
                group_ids=normalize_group_ids(group_ids),
                message=validate_message(message),
                enabled=bool(enabled),
                kind=kind if kind in VALID_KINDS else "text",
                recurring=bool(recurring),
                origin=origin if origin in VALID_ORIGINS else "web",
                created_at=now,
                updated_at=now,
                run_at=normalized_run_at,
                owner_user_id=str(owner_user_id or ""),
                origin_role=str(origin_role or ""),
            )
            jobs.append(job)
            self._save_unlocked(jobs)
        return job

    _UPDATE_ALLOWED_FIELDS = {
        "cron",
        "group_ids",
        "message",
        "enabled",
        "kind",
        "recurring",
        "run_at",
        "origin_role",
        "origin",
    }

    def _update_locked(
        self, jobs: list[ScheduledMessage], index: int, effective: dict[str, Any]
    ) -> ScheduledMessage:
        data = jobs[index].to_dict()
        data.update(effective)
        data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        updated = ScheduledMessage.from_dict(data)
        if not updated.recurring and ({"cron", "recurring", "run_at"} & effective.keys()):
            validate_one_off_schedule(updated.cron, updated.run_at)
        jobs[index] = updated
        self._save_unlocked(jobs)
        return updated

    def update_for_audit(
        self, job_id: str, **fields: Any
    ) -> tuple[ScheduledMessage | None, ScheduledMessage | None]:
        """与 update 相同语义，但在同一锁视图内捕获 before/after，供审计日志取准确前置状态。

        返回 ``(before, after)``；任务不存在时两者皆为 None；
        无有效字段时为空操作，``after is before``，不落盘。
        """
        effective = {
            k: v for k, v in fields.items() if k in self._UPDATE_ALLOWED_FIELDS and v is not None
        }
        with configuration_write(self.data_dir), self._lock():
            jobs = self._load_unlocked()
            for i, job in enumerate(jobs):
                if job.id != job_id:
                    continue
                if not effective:
                    return job, job
                return job, self._update_locked(jobs, i, effective)
        return None, None

    def update(self, job_id: str, **fields: Any) -> ScheduledMessage | None:
        """更新指定字段（cron/group_ids/message/enabled/kind/recurring），
        返回更新后的任务；不存在返回 None。

        无有效字段时为空操作：直接返回当前任务，不产生 updated_at 跳动、
        落盘、审计与 reload 的副作用链。
        """
        _, after = self.update_for_audit(job_id, **fields)
        return after

    def set_enabled(self, job_id: str, enabled: bool) -> ScheduledMessage | None:
        return self.update(job_id, enabled=enabled)

    def remove(self, job_id: str) -> ScheduledMessage | None:
        with configuration_write(self.data_dir), self._lock():
            jobs = self._load_unlocked()
            for i, job in enumerate(jobs):
                if job.id == job_id:
                    removed = jobs.pop(i)
                    self._save_unlocked(jobs)
                    return removed
        return None
