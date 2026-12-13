"""更新期间自选列表必须显示**上一次成功更新的数据**，而不是留白。

## 用户口径（2026-11-27）
> 「我不是说过，在数据更新的时候，你可以先显示之前还缓存留下的数据吗？
>  比如周二的数据正在更新，那就可以先显示周一的数据嘛。为什么一定要留空白呢？」

## 改前
主库被更新子进程写锁挡住时，`_fetch_stock_info` 直接降级 → 名称/指标全 `None`
→ 自选表格一整屏破折号、名称列只能拿代码兜底。

## 改后
同一份查询改打到 `screening_snapshot.duckdb`（上一次成功更新后物化，
`stock_meta` 6,286 行 + `indicator_snapshot` 5,575 行，列齐全，且**不受主库写锁影响**），
响应里 `enrichment="screening_snapshot"` + `enrichment_as_of` 说明是哪一轮的数据。
"""

from __future__ import annotations

import csv
import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.web.api.screening as screening_api
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.sqlite_store import SQLiteStore
from app.web.api.watchlist import router as watchlist_router
from tests.support.seed import CURRENT_TIMESTAMP, Seed
from tests.support.seed_sqlite import SeedSqlite

from .test_watchlist_groups_registry import _client


class _LockedDuck:
    """主库被写进程持锁的鸭子类型（只读查询一律抛 `DuckDBReadLockedError`）。"""

    def __init__(self) -> None:
        self.calls = 0

    def read_query(self, sql: str, params: Any = None) -> list[dict]:
        self.calls += 1
        from app.core.storage.duckdb_store import DuckDBReadLockedError

        raise DuckDBReadLockedError("File is already open in another process")


def test_watchlist_falls_back_to_screening_snapshot(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主库锁住 → 走物化快照，名称与指标必须有值（不许留白）。"""

    client = _client(sqlite_store, _LockedDuck())
    SeedSqlite(sqlite_store).watchlist("600519", group_name="我的自选")

    # 假快照 store：证明 list_watchlist 真的会去开 SnapshotStore 并复用它
    opened: list[Any] = []

    class FakeSnapshotStore:
        as_of = None  # 真实 `SnapshotStore` 不传 info 时就是 None；时点从 meta 表读

        def __init__(self, path: Any, info: Any = None) -> None:
            opened.append(path)

        def read_query(self, sql: str, params: Any = None) -> list[dict]:
            if "screening_snapshot_meta" in sql:
                return [{"built_at": "2026-11-25T11:41:50+00:00"}]
            return [{
                "stock_code": "600519", "name": "贵州茅台", "exchange": "SSE",
                "csrc_l1": "制造业", "listing_date": "2001-08-27",
                "latest_close": 1500.0, "pe_ttm": 22.5, "pb_mrq": 8.1,
                "roe": 0.31, "gross_margin": 0.91, "net_margin": 0.52,
                "debt_ratio": 0.18, "revenue_yoy": 0.16, "net_profit_yoy": 0.19,
                "dividend_yield": 0.021, "total_market_cap": 1.9e12,
                "circ_market_cap": 1.9e12,
            }]

    monkeypatch.setattr(
        "app.core.storage.screening_snapshot.SnapshotStore", FakeSnapshotStore,
    )
    monkeypatch.setattr(
        "app.core.storage.screening_snapshot.snapshot_path", lambda duck: "fake.duckdb",
    )

    body = client.get("/api/watchlist/list").json()
    item = body["items"][0]

    assert body["enrichment"] == "screening_snapshot", body.get("enrichment")
    assert body["enrichment_as_of"] == "2026-11-25T11:41:50+00:00", body["enrichment_as_of"]
    assert opened, "必须真的去开物化快照"
    # 关键：**不许留白**
    assert item["name"] == "贵州茅台", item["name"]
    assert item["pe_ttm"] == 22.5, item["pe_ttm"]
    assert item["roe"] == 0.31, item["roe"]
    assert item["total_market_cap"] == 1.9e12


def test_watchlist_degrades_when_snapshot_also_unavailable(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照也读不到时，仍按"不可用"降级 —— 分组与代码照常可见，不许整页失败。"""
    client = _client(sqlite_store, _LockedDuck())
    SeedSqlite(sqlite_store).watchlist("600519", group_name="我的自选")

    class BoomStore:
        def __init__(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("snapshot missing")

    monkeypatch.setattr("app.core.storage.screening_snapshot.SnapshotStore", BoomStore)
    monkeypatch.setattr(
        "app.core.storage.screening_snapshot.snapshot_path", lambda duck: "nope.duckdb",
    )

    body = client.get("/api/watchlist/list").json()
    assert body["enrichment"] == "unavailable"
    assert [i["stock_code"] for i in body["items"]] == ["600519"]


# 旧空锁扁平 scalar 排名：refresh 真实运行 -> confidence/columns/CSV 溯源

_GROUP = "规则刷新组"
_ARTIFACT = {"custom_metric": {"version": 2, "content_hash": "hash-v2"}}
_LEGACY_RULE = {"columns": ["stock_code", "custom_metric_market_rank"]}
_LEGACY_COLUMNS = ["stock_code", {"field": "custom_metric", "rank_mode": "market_rank"}]


def _seed_rank_market(duck: DuckDBStore) -> None:
    seed = Seed(duck)
    seed.stocks(
        [("000001", "A"), ("000002", "B")], is_listed=True, csrc_l1="制造业",
        is_st=False, is_suspended=False, listing_date="2000-01-01",
    )
    seed.snapshots([
        {
            "stock_code": code, "report_date": "2025-12-31",
            "calculated_at": CURRENT_TIMESTAMP, "data_version": "fixture",
            "pe_ttm": pe,
        }
        for code, pe in (("000001", 30.0), ("000002", 10.0))
    ])
    for code, value in (("000001", 2), ("000002", 1)):
        seed.source_audit(
            code, "custom_metric_market_rank", report_date="2025-12-31",
            value=value, source="fixture_audit", fetch_batch_id="fixture",
            fetch_time=CURRENT_TIMESTAMP, raw_response_hash="a" * 64,
            confidence="strict",
        )


def _refresh_client(
    sqlite: SQLiteStore, duck: DuckDBStore, monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.setattr(screening_api, "_require_current_screenability", lambda request: {
        "lock_active": False, "data_as_of": None, "readiness_source": "computed",
    })
    monkeypatch.setattr(screening_api, "_masked_indicator_fields", lambda request: set())
    app = FastAPI()
    app.state.sqlite = sqlite
    app.state.duck = duck
    app.include_router(watchlist_router)
    app.include_router(screening_api.router)
    return TestClient(app)


def test_refresh_resolves_legacy_empty_lock_and_persists_effective_metadata(
    sqlite_store: SQLiteStore, duckdb_store: DuckDBStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空锁历史规则由 refresh 真实运行：写 effective 锁、canonical 列、CSV 可溯源。"""
    _seed_rank_market(duckdb_store)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "custom_metric", 2, "pe_ttm", status="published", content_hash="hash-v2",
    )
    seed.screening_rule("空锁刷新规则", 1, json.dumps(_LEGACY_RULE), status="saved")
    rule_id = int(sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["空锁刷新规则"],
    )[0]["id"])
    sqlite_store.execute(
        "INSERT INTO screening_results "
        "(title, rule_id, rule_version, data_date, result_json, columns_json, sort_json, "
        " confidence_summary, base_pool_config) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "旧结果", rule_id, 1, "2025-12-31", "[]",
            json.dumps(_LEGACY_COLUMNS), "[]", "{}", "{}",
        ],
    )
    old_result_id = int(sqlite_store.query(
        "SELECT MAX(id) AS id FROM screening_results",
    )[0]["id"])
    for code in ("000001", "000002"):
        seed.watchlist(
            code, group_name=_GROUP, source_rule_id=rule_id,
            source_result_id=old_result_id,
        )

    client = _refresh_client(sqlite_store, duckdb_store, monkeypatch)
    response = client.post("/api/watchlist/refresh", json={"group_name": _GROUP})
    assert response.status_code == 200, response.text
    assert response.json()["added"] == 2
    assert response.json()["removed"] == 2

    new_result = sqlite_store.query(
        "SELECT * FROM screening_results ORDER BY id DESC LIMIT 1",
    )[0]
    new_result_id = int(new_result["id"])
    assert new_result_id != old_result_id
    assert json.loads(new_result["columns_json"]) == [
        "stock_code", "custom_metric_market_rank",
    ]
    assert json.loads(new_result["confidence_summary"])["locked_indicators"] == _ARTIFACT
    assert {
        row["stock_code"]: row["custom_metric_market_rank"]
        for row in json.loads(new_result["result_json"])
    } == {"000001": 2, "000002": 1}
    assert all(row.get("_report_date") for row in json.loads(new_result["result_json"]))

    # 历史对象的旧结果原样保留；规则 raw JSON / 空锁不被刷新。
    old_result = sqlite_store.query(
        "SELECT columns_json FROM screening_results WHERE id = ?", [old_result_id],
    )[0]
    assert json.loads(old_result["columns_json"]) == _LEGACY_COLUMNS
    rule_row = sqlite_store.query(
        "SELECT rule_json, locked_indicators FROM screening_rules WHERE id = ?", [rule_id],
    )[0]
    assert json.loads(rule_row["rule_json"]) == _LEGACY_RULE
    assert json.loads(rule_row["locked_indicators"]) == {}
    rows = sqlite_store.query(
        "SELECT stock_code, source_result_id FROM watchlist "
        "WHERE group_name = ? ORDER BY stock_code",
        [_GROUP],
    )
    assert [(row["stock_code"], row["source_result_id"]) for row in rows] == [
        ("000001", new_result_id), ("000002", new_result_id),
    ]

    # 刷新生成的结果必须能导出：锁元数据取运行冻结值，字段溯源真实可查。
    exported = client.post(
        "/api/screening/export_csv", json={"result_id": new_result_id},
    )
    assert exported.status_code == 200, exported.text
    lines = exported.json()["csv"].splitlines()
    header = next(iter(csv.reader([lines[0]])))
    for line in lines[1:]:
        row = next(iter(csv.reader([line])))
        assert json.loads(row[header.index("_locked_indicators")]) == _ARTIFACT
        provenance = json.loads(row[header.index("_field_provenance")])
        assert provenance["custom_metric_market_rank"]["source"] == "fixture_audit"
