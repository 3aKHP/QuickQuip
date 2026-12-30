from contextlib import contextmanager
from quickquip.common.config_writes import configuration_write
import logging
import tomllib
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from filelock import FileLock
from pydantic import BaseModel, Field

from quickquip.app.web.audit import audit_logger
from quickquip.app.web import auth
from quickquip.app.web.action_queue import action_queue
from quickquip.common.paths import CONFIG_DIR

router = APIRouter()
logger = logging.getLogger(__name__)

_CONFIG_DIR = CONFIG_DIR
_MAX_CONTENT_BYTES = 65536

# Whitelist of editable root-level config files. Persona files live under
# config/personas/ and are served by the dedicated personas router.
_CONFIG_FILES: dict[str, dict] = {
    "generation": {
        "filename": "generation.toml",
        "label": "多模态产出配置",
        "description": "图片与语音生成配置；后续视频产出也将归入这里",
    },
    "chat_rules": {
        "filename": "chat_rules.toml",
        "label": "聊天规则",
        "description": "文本规则、语境规则、限流与连锁游戏配置",
    },
    "games": {
        "filename": "games.toml",
        "label": "游戏配置",
        "description": "金币签到倍率、各游戏赌注/CD/超时等参数",
    },
    "awakening": {
        "filename": "awakening.toml",
        "label": "唤醒配置",
        "description": "按群唤醒延长、兴趣话题、相关性判定和无聊冒泡参数",
    },
    "niuniu_text": {
        "filename": "niuniu_text.toml",
        "label": "牛牛文案",
        "description": "牛牛大作战全部事件文案与长度评价",
    },
    "niuniu_text_safe": {
        "filename": "niuniu_text_safe.toml",
        "label": "牛牛文案（安全版）",
        "description": "牛牛大作战和谐版文案，仅覆写需要无害化的事件",
    },
}


class ConfigBody(BaseModel):
    content: str = Field(max_length=_MAX_CONTENT_BYTES)


def _resolve(key: str) -> Path:
    if key == "llm":
        raise HTTPException(status_code=410, detail={
            "code": "llm_configuration_migrated",
            "message": "LLM 配置由数据库管理，请使用 /ops/api/llm-configuration",
            "field_path": "", "details": None,
        })
    entry = _CONFIG_FILES.get(key)
    if entry is None:
        raise HTTPException(status_code=404, detail="unknown config key")
    return _CONFIG_DIR / entry["filename"]


@contextmanager
def _lock_for(path: Path):
    with configuration_write(_CONFIG_DIR.parent / "data"), FileLock(str(path) + ".lock"):
        yield


@router.get("/config")
def list_configs():
    items = []
    for key, entry in _CONFIG_FILES.items():
        path = _CONFIG_DIR / entry["filename"]
        exists = path.exists()
        items.append({
            "key": key,
            "filename": entry["filename"],
            "label": entry["label"],
            "description": entry["description"],
            "exists": exists,
            "size": path.stat().st_size if exists else 0,
            "mtime": int(path.stat().st_mtime) if exists else 0,
        })
    return {"configs": items}


@router.get("/config/{key}")
def get_config(key: str):
    path = _resolve(key)
    if not path.exists():
        return {"key": key, "content": "", "missing": True}
    return {"key": key, "content": path.read_text(encoding="utf-8"), "missing": False}


@router.put("/config/{key}")
def put_config(key: str, body: ConfigBody, request: Request):
    if key == "generation":
        auth.ensure_sudo_or_raise(request, fresh=True)
    path = _resolve(key)
    try:
        parsed_toml = tomllib.loads(body.content)
    except tomllib.TOMLDecodeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if key == "generation":
        from quickquip.generation.config import (
            _validate_base_url,
            generation_environment_sections,
        )

        for section in generation_environment_sections(parsed_toml):
            providers = section["section"].get("providers", [])
            if not isinstance(providers, list):
                continue
            for entry in providers:
                if not isinstance(entry, dict):
                    continue
                base_url = str(entry.get("base_url", "")).strip()
                if not base_url:
                    continue
                label = f"{section['path']}.{entry.get('id', '?')}"
                if err := _validate_base_url(label, base_url):
                    raise HTTPException(status_code=400, detail=err)
    if key == "chat_rules":
        from quickquip.chat.config import ChatRulesValidationError, validate_chat_rules_toml

        try:
            validate_chat_rules_toml(body.content)
        except ChatRulesValidationError as e:
            raise HTTPException(status_code=400, detail=str(e))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with _lock_for(path):
        if key == "generation":
            auth.ensure_sudo_or_raise(request, fresh=True)
        try:
            tmp.write_text(body.content, encoding="utf-8")
            tmp.replace(path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
    logger.warning("config updated via web admin: %s (%d bytes)", key, len(body.content))
    audit_logger.log(
        request,
        action="update",
        target_type="config",
        target_id=key,
    )
    from quickquip.app.web.action_queue import ActionQueueFullError

    if key == "awakening":
        try:
            action_queue.enqueue("awakening_reload")
        except ActionQueueFullError:
            logger.warning("awakening_reload enqueue skipped because action queue is full")
        effect = "auto_reloading"
    elif key == "chat_rules":
        # 同步刷新 Web 进程内的规则缓存，使「规则开关」与「规则试跑」立即可见最新配置
        from quickquip.app.message_pipeline import reload_chat_rules_pipeline

        try:
            reload_chat_rules_pipeline()
        except Exception:
            logger.warning("web process chat_rules cache refresh failed", exc_info=True)
        try:
            action_queue.enqueue("rules_reload")
        except ActionQueueFullError:
            logger.warning("rules_reload enqueue skipped because action queue is full")
        effect = "auto_reloading"
    else:
        # generation / games / niuniu_text* 无 reload 机制，需重启生效。
        effect = "restart_needed"
    return {"ok": True, "effect": effect}
