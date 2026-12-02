"""事故出处：reports/200 / 2026-12-02。

守住 `/api/health` 的**存活语义**：进程能应答就 200，业务降级只写进响应体。

旧实现（`app/web/main.py::health_check`）把"双库探针能读"当成"服务活着"：
更新子进程持 DuckDB 写锁期间，探针抛 `Cannot open file ... already open in
PID 109704` → 整条探活 503。外部守护/负载均衡/人把 503 读成"服务不可用"，
于是"正在正常更新"和"进程真的挂了"不可区分（用户原话："现在进程卡死运行
一天你都不知道"）。

新响应体：

    {"status": "ok" | "degraded", "version", "config_loaded", "frontend_build",
     "degraded_reasons": ["auto_update_running" | "readiness_checking" | "db_locked"],
     "auto_update": {"running": bool, "elapsed_seconds": int | None}}

本文件逐条守住这些契约：
1. 无降级 → 200 + `status="ok"` + `degraded_reasons == []`；
2. 更新运行中（`job_logs` 有 running 行）→ **200** + `status="degraded"` +
   `"auto_update_running"`，`auto_update.elapsed_seconds >= 0`（由该行
   `started_at` 现算）；
3. readiness 处于 checking → 200 + `"readiness_checking"`；
4. 降级时既有字段（version/config_loaded/frontend_build）仍在，旧调用方不破；
5. 写锁窗口（2026-12-02 的 503 现场）→ 200 + `"db_locked"`；跨进程更新锁
   → 200 + `"auto_update_running"`；
6. 真故障（双库探针读不出来、且没有任何写窗口解释）→ 仍沿用旧的 503 +
   `detail.status="unavailable"`，不新增失败面。

兼容性结论（全仓 `grep -rn "api/health"`，排除 `.agents/`、`build/`、`.venv/`）：
* `start.bat:17` —— 唯一解析响应体的调用方：要求 **200 且** `"status":"ok"`
  才算"已有实例"。它在更新窗口**今天就已经拿不到 200**（旧实现同样 503 →
  `Invoke-WebRequest` 抛错 → 判定未运行），所以本改动没有让它更糟；把它改成
  认 degraded 或改探 `/api/session` 属于 `start.bat` 的修复，不在本次写入范围
  （reports/113 §104 已登记该遗留风险）。
* `scripts/build-release.ps1:99` —— 只看状态码 200（窗口内由 503 变 200，更稳）。
* `.planning/*.ps1` —— 会话期手工探针，等 200（同上，更稳）。
* 前端 `app/web/static` 里没有任何 `/api/health` 调用。
* `tests/regression/test_web_composition_root.py::test_health_reports_database_unavailability`
  —— 断言的是"真故障 503"，本文件第 6 条同样守住该语义，不冲突。
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.web.main as web_main
from app.core.config import Config
from app.core.data_quality import checking_data_readiness
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet
from app.core.storage.sqlite_store import SQLiteStore

# 完成态的 readiness 快照（正式库里它是 `read_cached_data_readiness()` 的产物）。
_READY_READINESS = {
    "ready": True,
    "checking": False,
    "stock_count": 5_580,
    "missing": {},
    "missing_counts": {},
    "warning_codes": [],
}


def _build_app(
    database_paths: DatabasePathSet,
    duck: DuckDBStore,
    sqlite: SQLiteStore,
    *,
    monkeypatch: pytest.MonkeyPatch,
    startup_readiness: dict | None = None,
) -> tuple[TestClient, FastAPI]:
    """建真实 app（schema 已就绪），并把"本进程有更新子进程在跑"的标志清零。"""
    monkeypatch.setattr(web_main, "_auto_update_child_active", False)
    app = web_main.create_app(
        paths=database_paths,
        config=Config({}, paths=database_paths),
        duck=duck,
        sqlite=sqlite,
        startup_readiness=dict(startup_readiness or _READY_READINESS),
    )
    return TestClient(app), app


def _insert_running_update_job(sqlite: SQLiteStore, *, age_seconds: int) -> None:
    """桩一条正在跑的增量更新作业（字段与 `update.py::_start_job` 一致）。"""
    started_at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    sqlite.execute(
        "INSERT INTO job_logs (job_type, status, started_at) "
        "VALUES ('incremental_update', 'running', ?)",
        [started_at],
    )


def test_health_is_ok_when_nothing_is_degraded(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1. 正常 → 200 且 status="ok"、degraded_reasons=[]（与旧行为完全一致）。"""
    client, _app = _build_app(
        database_paths, duckdb_store, sqlite_store, monkeypatch=monkeypatch,
    )

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["degraded_reasons"] == []
    assert body["auto_update"] == {"running": False, "elapsed_seconds": None}


def test_health_stays_200_while_auto_update_is_running(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2. 更新运行中 → **200**（不是 503）+ degraded + elapsed 由 started_at 现算。"""
    client, app = _build_app(
        database_paths, duckdb_store, sqlite_store, monkeypatch=monkeypatch,
    )
    _insert_running_update_job(app.state.sqlite, age_seconds=90)

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert "auto_update_running" in body["degraded_reasons"]
    assert body["auto_update"]["running"] is True
    # 桩的 started_at 是 90s 前：证明 elapsed 来自 job_logs.started_at，不是常数 0。
    assert body["auto_update"]["elapsed_seconds"] >= 90


def test_health_reports_readiness_checking_as_degraded(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3. readiness 正在 checking → 200 且 degraded_reasons 含 readiness_checking。"""
    client, _app = _build_app(
        database_paths,
        duckdb_store,
        sqlite_store,
        monkeypatch=monkeypatch,
        startup_readiness=checking_data_readiness(),
    )

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert "readiness_checking" in body["degraded_reasons"]


def test_degraded_health_keeps_legacy_fields(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4. 降级分支与正常分支同形：既有字段一个都不能少、取值不能变。"""
    client, app = _build_app(
        database_paths, duckdb_store, sqlite_store, monkeypatch=monkeypatch,
    )
    normal = client.get("/api/health").json()
    _insert_running_update_job(app.state.sqlite, age_seconds=5)

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["degraded_reasons"], "这一条必须真的走降级分支，否则断言无意义"
    for key in ("status", "version", "config_loaded", "frontend_build"):
        assert key in body, f"降级响应丢了既有字段 {key}"
    assert body["version"] == normal["version"] == "0.1.0"
    assert body["config_loaded"] is normal["config_loaded"] is True
    assert body["frontend_build"] == normal["frontend_build"]
    # 旧契约的 4 个字段必须全在；降级/正常两个分支的字段集合完全一致
    # （新字段只追加，不删不改名 —— 老调用方按 key 取值不会 KeyError）。
    legacy_keys = {"status", "version", "config_loaded", "frontend_build"}
    assert legacy_keys <= set(body)
    assert set(body) == set(normal)


def test_health_is_200_when_duckdb_write_lock_is_held(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5. 2026-12-02 现场：外部写进程持 DuckDB 写锁 → 200 + db_locked。

    旧实现在这里返回 503（探针撞 "Cannot open file ... already open"）。
    """
    client, app = _build_app(
        database_paths, duckdb_store, sqlite_store, monkeypatch=monkeypatch,
    )
    lock_path = app.state.duck.db_path.parent / ".duckdb.write.lock"
    lock_path.write_text(f"pid={os.getpid()}\n", encoding="ascii")

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert "db_locked" in body["degraded_reasons"]


def test_health_is_200_when_update_lock_file_is_live(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5b. 跨进程更新锁（无 job 行也能认）→ 200 + auto_update_running。"""
    client, app = _build_app(
        database_paths, duckdb_store, sqlite_store, monkeypatch=monkeypatch,
    )
    lock_path = app.state.duck.db_path.parent / ".value-dashboard.update.lock"
    lock_path.write_text(f"pid={os.getpid()}\n", encoding="ascii")

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert "auto_update_running" in body["degraded_reasons"]
    assert body["auto_update"] == {"running": True, "elapsed_seconds": 0}


def test_health_keeps_503_for_unexplained_probe_failure(
    database_paths: DatabasePathSet,
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """6. 真故障（读失败且无写窗口解释）→ 沿用旧的 503，失败面不扩大。"""
    client, app = _build_app(
        database_paths, duckdb_store, sqlite_store, monkeypatch=monkeypatch,
    )

    def _explode(*_args: object, **_kwargs: object) -> list[dict]:
        raise RuntimeError("database file is corrupt")

    monkeypatch.setattr(app.state.duck, "read_query", _explode)

    response = client.get("/api/health")

    assert response.status_code == 503
    assert response.json()["detail"]["status"] == "unavailable"
