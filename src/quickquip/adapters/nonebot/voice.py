from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
import os
from pathlib import Path

from quickquip.common.http_client import (
    HttpNetworkError,
    ResponseTooLargeError,
    SafeHttpError,
    UnsafeRedirectError,
    UnsafeUrlError,
    UnsupportedContentTypeError,
    UpstreamStatusError,
    afetch_untrusted_bytes,
)
from quickquip.common.sanitize import sanitize_error_message
from quickquip.generation.asr import transcribe_audio
from quickquip.generation.audio_transcode import (
    DEFAULT_ASR_MAX_DECODED_BYTES,
    normalize_audio_for_asr,
)
from quickquip.generation.errors import GenerationProviderError
from quickquip.generation.service import generation_service

logger = logging.getLogger(__name__)

MAX_RECORD_SEGMENTS = 2
ONEBOT_RECORD_DIR_ENV = "QUICKQUIP_ONEBOT_RECORD_DIR"


@dataclass(slots=True)
class VoiceTranscription:
    text: str
    source: str = "asr"


def _iter_record_segments(message):
    for segment in list(message):
        segment_type = getattr(segment, "type", None)
        data = getattr(segment, "data", None)
        if segment_type is None and isinstance(segment, dict):
            segment_type = segment.get("type", "")
        if data is None and isinstance(segment, dict):
            data = segment.get("data", {})
        if str(segment_type or "") == "record":
            yield data or {}


def has_record_segment(message) -> bool:
    return any(True for _ in _iter_record_segments(message))


def format_voice_transcripts(transcripts: list[VoiceTranscription]) -> str:
    lines = [item.text.strip() for item in transcripts if item.text.strip()]
    if not lines:
        return ""
    if len(lines) == 1:
        return f"[语音转文字：{lines[0]}]"
    return "\n".join(f"[语音{index}转文字：{text}]" for index, text in enumerate(lines, start=1))


def append_voice_transcripts(text: str, transcripts: list[VoiceTranscription]) -> str:
    formatted = format_voice_transcripts(transcripts)
    if not formatted:
        return text.strip()
    base = text.strip()
    return f"{base}\n{formatted}" if base else formatted


def extract_embedded_voice_transcripts(message) -> list[VoiceTranscription]:
    transcripts: list[VoiceTranscription] = []
    for data in _iter_record_segments(message):
        for key in ("text", "transcript", "transcription"):
            text = str(data.get(key, "") or "").strip()
            if text:
                transcripts.append(VoiceTranscription(text=text, source="segment"))
                break
        if len(transcripts) >= MAX_RECORD_SEGMENTS:
            break
    return transcripts


async def transcribe_message_records(
    bot,
    message,
    *,
    allow_asr: Callable[[], bool] | None = None,
) -> list[VoiceTranscription]:
    if not has_record_segment(message):
        return []

    embedded = extract_embedded_voice_transcripts(message)
    if embedded:
        return embedded

    config = generation_service.get_config()
    if config.load_error or not config.asr.enabled:
        return []
    resolved = generation_service.resolve_asr_model()
    if resolved is None:
        return []
    if allow_asr is not None and not allow_asr():
        logger.info("voice ASR skipped by rate limit")
        return []

    transcripts: list[VoiceTranscription] = []
    for index, data in enumerate(_iter_record_segments(message)):
        if index >= MAX_RECORD_SEGMENTS:
            break
        file_ref = str(data.get("file", "") or "").strip()
        url = str(data.get("url", "") or "").strip()
        if not file_ref and not url:
            continue
        try:
            audio_bytes, filename, mime_type = await _load_record_audio(
                bot=bot,
                file_ref=file_ref,
                url=url,
                max_audio_bytes=config.asr.max_audio_bytes,
                max_decoded_bytes=config.asr.max_decoded_bytes,
            )
            result = await transcribe_audio(
                resolved.model_config,
                resolved.provider,
                audio_bytes,
                filename=filename,
                mime_type=mime_type,
            )
        except GenerationProviderError:
            logger.info("voice ASR skipped for one record segment", exc_info=True)
            continue
        if result.text:
            transcripts.append(VoiceTranscription(text=result.text, source="asr"))
    return transcripts


def _configured_record_dir() -> Path | None:
    raw = os.getenv(ONEBOT_RECORD_DIR_ENV, "").strip()
    if not raw:
        return None
    try:
        candidate = Path(raw).resolve(strict=True)
    except OSError:
        return None
    if not candidate.is_dir():
        return None
    return candidate


def _read_allowed_local_record(local_path: str, max_audio_bytes: int) -> tuple[bytes, str]:
    allowed_dir = _configured_record_dir()
    if allowed_dir is None:
        raise GenerationProviderError(
            f"未启用本地语音文件读取（需显式配置 {ONEBOT_RECORD_DIR_ENV}）"
        )
    try:
        resolved = Path(local_path).resolve(strict=True)
    except OSError as exc:
        raise GenerationProviderError(f"语音文件不可读取：{exc}") from exc
    if not resolved.is_relative_to(allowed_dir) or not resolved.is_file():
        raise GenerationProviderError("语音文件路径超出允许目录")
    try:
        with resolved.open("rb") as fh:
            data = fh.read(max_audio_bytes + 1)
    except OSError as exc:
        raise GenerationProviderError(f"语音文件读取失败：{exc}") from exc
    if len(data) > max_audio_bytes:
        raise GenerationProviderError("语音文件过大，跳过 ASR")
    return data, resolved.name or "voice"


async def _load_record_audio(
    *,
    bot,
    file_ref: str,
    url: str,
    max_audio_bytes: int,
    max_decoded_bytes: int = DEFAULT_ASR_MAX_DECODED_BYTES,
) -> tuple[bytes, str, str]:
    if url.startswith(("http://", "https://")):
        raw_bytes, filename = await _download_audio(url, max_audio_bytes=max_audio_bytes)
    elif file_ref.startswith(("http://", "https://")):
        raw_bytes, filename = await _download_audio(file_ref, max_audio_bytes=max_audio_bytes)
    else:
        record_ref = await _resolve_record_path(bot, file_ref)
        if record_ref.startswith(("http://", "https://")):
            raw_bytes, filename = await _download_audio(record_ref, max_audio_bytes=max_audio_bytes)
        else:
            raw_bytes, filename = await asyncio.to_thread(
                _read_allowed_local_record, record_ref, max_audio_bytes
            )

    normalized = await normalize_audio_for_asr(
        raw_bytes,
        filename=filename,
        max_audio_bytes=max_audio_bytes,
        max_decoded_bytes=max_decoded_bytes,
    )
    return normalized.data, normalized.filename, normalized.mime_type


async def _resolve_record_path(bot, file_ref: str) -> str:
    if not file_ref:
        raise GenerationProviderError("OneBot get_record 缺少 file 引用")

    result = None
    if hasattr(bot, "get_record"):
        result = await bot.get_record(file=file_ref, out_format="wav")
    elif hasattr(bot, "call_api"):
        result = await bot.call_api("get_record", file=file_ref, out_format="wav")
    if isinstance(result, dict):
        record_url = str(result.get("url", "") or "").strip()
        if record_url.startswith(("http://", "https://")):
            return record_url
        record_file = str(result.get("file", "") or "").strip()
        if record_file:
            return record_file
    raise GenerationProviderError("OneBot get_record 未返回可读取文件")


async def _download_audio(url: str, *, max_audio_bytes: int) -> tuple[bytes, str]:
    try:
        resp = await afetch_untrusted_bytes(
            url,
            headers={"User-Agent": "QuickQuip/1.0"},
            max_redirects=3,
            max_bytes=max_audio_bytes,
            timeout=30.0,
            wall_timeout=30.0,
        )
    except UpstreamStatusError as exc:
        raise GenerationProviderError(f"语音下载失败：HTTP {exc.status_code}") from exc
    except ResponseTooLargeError as exc:
        raise GenerationProviderError("语音文件过大，跳过 ASR") from exc
    except (UnsafeUrlError, UnsafeRedirectError, UnsupportedContentTypeError) as exc:
        raise GenerationProviderError(f"语音地址不受支持：{exc}") from exc
    except (HttpNetworkError, SafeHttpError) as exc:
        raise GenerationProviderError(
            f"语音下载失败：{sanitize_error_message(str(exc))}"
        ) from exc
    filename = Path(url.split("?", 1)[0]).name or "voice"
    return resp.body, filename
