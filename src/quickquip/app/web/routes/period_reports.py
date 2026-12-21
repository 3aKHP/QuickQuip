import logging
import re
import sqlite3
from functools import lru_cache

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from quickquip.app.web.audit import audit_logger
from quickquip.app.web.generation_log import generation_log_response
from quickquip.chat.report_publication import (
    BLOCKED_PARAMS, blocked_projection, publication_blocked,
)
from quickquip.common.paths import PERIOD_REPORTS_DB_PATH

router = APIRouter()
logger = logging.getLogger(__name__)

_DB = PERIOD_REPORTS_DB_PATH

_GROUP_ID_RE = re.compile(r"^\d{5,12}$")
# period_key：周报 YYYY-Www（2026-W24），月报 YYYY-MM（2026-06）
_PERIOD_KEY_RE = re.compile(r"^\d{4}-(?:W\d{2}|\d{2})$")
_VALID_PERIOD_TYPES = {"weekly", "monthly"}


@lru_cache(maxsize=None)
def _ensure_store_schema(db_path: str) -> None:
    """实例化一次 store 以触发惰性迁移（run_id 列）。web 进程平时不实例化
    报文 store，generation-log 直接 SELECT run_id，须先确保列存在。"""
    from quickquip.chat.period_report import PeriodReportStore

    PeriodReportStore(db_path)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_DB))
    conn.row_factory = sqlite3.Row
    return conn


def _validate_group_id(group_id: str) -> None:
    if not _GROUP_ID_RE.match(group_id):
        raise HTTPException(status_code=422, detail="group_id must be 5-12 digits")


def _validate_period_type(period_type: str) -> None:
    if period_type not in _VALID_PERIOD_TYPES:
        raise HTTPException(status_code=422, detail="period_type must be weekly or monthly")


def _validate_period_key(period_key: str) -> None:
    if not _PERIOD_KEY_RE.match(period_key):
        raise HTTPException(status_code=422, detail="period_key must be YYYY-Www or YYYY-MM")


@router.get("/period-reports/{group_id}/{period_type}")
def list_period_reports(group_id: str, period_type: str):
    _validate_group_id(group_id)
    _validate_period_type(period_type)
    if not _DB.exists():
        return []
    conn = _connect()
    try:
        blocked = blocked_projection(conn, "period_reports")
        rows = conn.execute(
            f"""SELECT group_id, period_type, period_key, generated_at, published_at,
                      model_used, char_count,
                      ({blocked}) AS publication_blocked
               FROM period_reports
               WHERE group_id = ? AND period_type = ?
               ORDER BY period_key DESC""",
            (*BLOCKED_PARAMS, group_id, period_type),
        ).fetchall()
        return [dict(r, publication_blocked=bool(r["publication_blocked"])) for r in rows]
    finally:
        conn.close()


@router.get("/period-reports/{group_id}/{period_type}/{period_key}")
def get_period_report(group_id: str, period_type: str, period_key: str):
    _validate_group_id(group_id)
    _validate_period_type(period_type)
    _validate_period_key(period_key)
    if not _DB.exists():
        raise HTTPException(status_code=404, detail="db not found")
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM period_reports "
            "WHERE group_id = ? AND period_type = ? AND period_key = ?",
            (group_id, period_type, period_key),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="period report not found")
        result = dict(row)
        result["publication_blocked"] = publication_blocked(result)
        return result
    finally:
        conn.close()


@router.get(
    "/period-reports/{group_id}/{period_type}/{period_key}/text",
    response_class=PlainTextResponse,
)
def get_period_report_text(group_id: str, period_type: str, period_key: str):
    _validate_group_id(group_id)
    _validate_period_type(period_type)
    _validate_period_key(period_key)
    if not _DB.exists():
        raise HTTPException(status_code=404, detail="db not found")
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT content FROM period_reports "
            "WHERE group_id = ? AND period_type = ? AND period_key = ?",
            (group_id, period_type, period_key),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="period report not found")
        return row["content"]
    finally:
        conn.close()


@router.get("/period-reports/{group_id}/{period_type}/{period_key}/generation-log")
def period_report_generation_log(group_id: str, period_type: str, period_key: str):
    """一份周报/月报的生成日志：为得到它经历的级联各跳（耗时/token/finish 等）。"""
    _validate_group_id(group_id)
    _validate_period_type(period_type)
    _validate_period_key(period_key)
    if not _DB.exists():
        raise HTTPException(status_code=404, detail="db not found")
    _ensure_store_schema(str(_DB))
    conn = _connect()
    try:
        row = conn.execute(
            """SELECT group_id, period_type, period_key, generated_at, run_id FROM period_reports
               WHERE group_id = ? AND period_type = ? AND period_key = ?""",
            (group_id, period_type, period_key),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="period report not found")
        prev = conn.execute(
            """SELECT generated_at FROM period_reports
               WHERE group_id = ? AND period_type = ? AND period_key < ?
               ORDER BY period_key DESC LIMIT 1""",
            (group_id, period_type, period_key),
        ).fetchone()
    finally:
        conn.close()
    return generation_log_response(
        dict(row), prev["generated_at"] if prev else None, feature="period_report",
    )


@router.delete("/period-reports/{group_id}/{period_type}/{period_key}")
def delete_period_report(group_id: str, period_type: str, period_key: str, request: Request):
    _validate_group_id(group_id)
    _validate_period_type(period_type)
    _validate_period_key(period_key)
    if not _DB.exists():
        raise HTTPException(status_code=404, detail="db not found")
    conn = _connect()
    try:
        cur = conn.execute(
            "DELETE FROM period_reports WHERE group_id = ? AND period_type = ? AND period_key = ?",
            (group_id, period_type, period_key),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="period report not found")
        logger.warning(
            "period report deleted: group=%s type=%s key=%s", group_id, period_type, period_key,
        )
        audit_logger.log(
            request,
            action="delete",
            target_type="period_report",
            target_id=f"{group_id}:{period_type}:{period_key}",
        )
        return {"ok": True}
    finally:
        conn.close()


@router.get("/period-reports-groups/{period_type}")
def list_period_report_groups(period_type: str):
    _validate_period_type(period_type)
    if not _DB.exists():
        return []
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT DISTINCT group_id FROM period_reports WHERE period_type = ? ORDER BY group_id",
            (period_type,),
        ).fetchall()
        return [r["group_id"] for r in rows]
    finally:
        conn.close()
