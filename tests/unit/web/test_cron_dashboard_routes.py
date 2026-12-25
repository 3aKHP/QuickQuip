from __future__ import annotations

import json

import pytest

fastapi = pytest.importorskip("fastapi")

from quickquip.app.web.routes import cron_dashboard  # noqa: E402


def _write_status_file(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_dashboard_reads_shared_status_file(tmp_path, monkeypatch):
    """生产形态：web 进程读 bot 进程落盘的 cron_jobs.json，无需同进程调度器。"""
    status_file = tmp_path / "cron_jobs.json"
    _write_status_file(status_file, {
        "updated_at": "2026-09-02T06:30:00+08:00",
        "jobs": [
            {
                "id": "scheduled_msg_sm_abc",
                "name": "scheduled_msg_sm_abc",
                "trigger": "cron[minute='30', hour='7']",
                "next_run": "2026-09-03T07:30:00+08:00",
                "last_run": "2026-09-02T07:30:01+08:00",
                "last_status": "ok",
                "last_error": None,
            }
        ],
    })
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", status_file)

    result = cron_dashboard.get_cron_dashboard()

    assert result["updated_at"] == "2026-09-02T06:30:00+08:00"
    job = result["jobs"][0]
    assert job["id"] == "scheduled_msg_sm_abc"
    assert job["last_status"] == "ok"
    assert job["next_run"] == "2026-09-03T07:30:00+08:00"


def test_dashboard_status_file_empty_jobs_is_authoritative(tmp_path, monkeypatch):
    """状态文件存在且 jobs 为空时如实返回空（bot 进程已确认无任务），不回退。"""
    status_file = tmp_path / "cron_jobs.json"
    _write_status_file(status_file, {"updated_at": "2026-09-02T06:30:00+08:00", "jobs": []})
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", status_file)

    result = cron_dashboard.get_cron_dashboard()

    assert result["jobs"] == []


def _isolate_scheduler(monkeypatch):
    """隔离全局 APScheduler 单例，避免同进程前序测试残留的未启动任务污染回退断言。"""
    import types

    monkeypatch.setitem(
        __import__("sys").modules,
        "nonebot_plugin_apscheduler",
        types.SimpleNamespace(
            scheduler=types.SimpleNamespace(
                get_jobs=lambda: [],
                add_job=lambda *a, **kw: None,
                scheduled_job=lambda *a, **kw: (lambda fn: fn),
            )
        ),
    )


def test_dashboard_missing_status_file_falls_back(tmp_path, monkeypatch):
    """状态文件缺失（本地开发、bot 未启动）时回退同进程调度器，最终返回空列表。"""
    _isolate_scheduler(monkeypatch)
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", tmp_path / "cron_jobs.json")

    result = cron_dashboard.get_cron_dashboard()

    assert result == {"jobs": [], "updated_at": None}


def test_dashboard_malformed_status_file_falls_back(tmp_path, monkeypatch):
    """状态文件写到一半/损坏时回退而不是 500。"""
    _isolate_scheduler(monkeypatch)
    status_file = tmp_path / "cron_jobs.json"
    status_file.write_text('{"jobs": [', encoding="utf-8")
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", status_file)

    result = cron_dashboard.get_cron_dashboard()

    assert result == {"jobs": [], "updated_at": None}


def test_dashboard_non_dict_status_file_falls_back(tmp_path, monkeypatch):
    """状态文件是合法 JSON 但顶层非对象（如数组）时回退而不是 500。"""
    _isolate_scheduler(monkeypatch)
    status_file = tmp_path / "cron_jobs.json"
    status_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", status_file)

    result = cron_dashboard.get_cron_dashboard()

    assert result == {"jobs": [], "updated_at": None}


def test_dashboard_handles_unstarted_apscheduler_job_without_next_run_time(tmp_path, monkeypatch):
    """回退同进程调度器时，未启动的 APScheduler Job 缺少 next_run_time 不得抛出 AttributeError。"""
    import types

    fake_job = types.SimpleNamespace(id="unstarted_job", name="unstarted", trigger="cron[]")
    monkeypatch.setitem(
        __import__("sys").modules,
        "nonebot_plugin_apscheduler",
        types.SimpleNamespace(
            scheduler=types.SimpleNamespace(
                get_jobs=lambda: [fake_job],
                add_job=lambda *a, **kw: None,
                scheduled_job=lambda *a, **kw: (lambda fn: fn),
            )
        ),
    )
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", tmp_path / "cron_jobs.json")

    result = cron_dashboard.get_cron_dashboard()

    assert result["updated_at"] is None
    assert len(result["jobs"]) == 1
    assert result["jobs"][0]["id"] == "unstarted_job"
    assert result["jobs"][0]["next_run"] is None


def test_cron_dashboard_non_utf8_file_falls_back(monkeypatch, tmp_path):
    """非 UTF-8 的状态文件走优雅回退（既有相邻缺口：UnicodeDecodeError
    曾逃出路由变 500，与「损坏 JSON 回退而非 500」的既有契约不符）。"""
    status_file = tmp_path / "cron_jobs.json"
    status_file.write_bytes('{"jobs": [{"id": "x", "last_error": "中文"}]}'.encode("gbk"))
    monkeypatch.setattr(cron_dashboard, "CRON_JOBS_JSON_PATH", status_file)

    assert cron_dashboard._read_status_file() is None
