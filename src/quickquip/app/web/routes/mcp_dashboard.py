from __future__ import annotations

import json

from fastapi import APIRouter

from quickquip.common.paths import MCP_STATUS_JSON_PATH
from quickquip.llm.config_document import compile_published_document
from quickquip.llm.config_service import get_config_service
from quickquip.llm.mcp.types import format_mcp_era_tag

router = APIRouter()

_STATUS_PATH = MCP_STATUS_JSON_PATH


def _read_status_file() -> dict | None:
    try:
        return json.loads(_STATUS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


@router.get("/mcp-dashboard")
def get_mcp_dashboard():
    # 1) Shared status file (written by bot process after each MCP sync)
    data = _read_status_file()
    if data and isinstance(data.get("statuses"), list):
        surface = data.get("surface") or {}
        admitted = set(surface.get("admitted_aliases", ()))
        server_tools: dict[str, list[dict]] = {}
        for b in data.get("bindings", []):
            sid = b["server_id"]
            if sid not in server_tools:
                server_tools[sid] = []
            server_tools[sid].append(
                {
                    "name": b["tool_name"],
                    "tool_name": b["tool_name"],
                    "alias": b.get("alias", ""),
                    "legacy_alias": b.get("legacy_alias", ""),
                    "admitted_to_main": b.get("alias") in admitted if surface else None,
                    "description": b["description"],
                }
            )

        servers = []
        for s in data["statuses"]:
            negotiation = s.get("negotiation", "legacy")
            era = s.get("era", "unknown")
            servers.append(
                {
                    "id": s["id"],
                    "transport": s.get("transport", ""),
                    "enabled": s.get("enabled", False),
                    "connected": s.get("connected", False),
                    "tool_count": s.get("tool_count", 0),
                    "discovered_count": s.get("discovered_count", s.get("tool_count", 0)),
                    "registered_count": s.get("registered_count", s.get("tool_count", 0)),
                    "main_admitted_count": sum(
                        bool(tool["admitted_to_main"]) for tool in server_tools.get(s["id"], [])
                    ) if surface else None,
                    "unmatched_exclude_tools": s.get("unmatched_exclude_tools", []),
                    "bindings_pending": s.get("bindings_pending", False),
                    "error": s.get("error"),
                    "detail": s.get("detail", ""),
                    "server_identity": s.get("server_identity", ""),
                    "negotiation": negotiation,
                    "era": era,
                    "era_tag": format_mcp_era_tag(negotiation, era),
                    "failure_kind": s.get("failure_kind", ""),
                    "negotiated_protocol_version": s.get("negotiated_protocol_version", ""),
                    "tools": server_tools.get(s["id"], []),
                    "runtime_available": True,
                }
            )
        return {"servers": servers, "surface": surface or None}

    # Published configuration describes expected servers; bot status is the runtime authority.
    service = get_config_service()
    published = service.read("published")
    config = compile_published_document(
        published["document"],
        config_dir=getattr(service, "config_dir", None),
        revision=published["revision"],
    )
    if config.load_error or not config.mcp.servers:
        return {"servers": []}

    servers = []
    for s in config.mcp.servers:
        negotiation = getattr(s, "negotiation", "legacy")
        servers.append(
            {
                "id": s.id,
                "transport": s.transport,
                "enabled": s.enabled,
                "connected": False,
                "tool_count": 0,
                "discovered_count": 0,
                "registered_count": 0,
                "main_admitted_count": None,
                "unmatched_exclude_tools": [],
                "bindings_pending": False,
                "error": None,
                "detail": "runtime 未连接（等待 bot 进程写入状态文件）",
                "negotiation": negotiation,
                "era": "unknown",
                "era_tag": "",
                "failure_kind": "",
                "negotiated_protocol_version": "",
                "tools": [],
                "runtime_available": False,
            }
        )
    return {"servers": servers}
