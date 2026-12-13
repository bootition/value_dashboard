"""reports/211：合法对象结果列必须跨 Web/CLI/运行入口保持原始语义。"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.cli.main as cli_main
import app.web.api.screening as screening_api
from app.core.storage import read_cache
from app.core.storage.duckdb_store import DuckDBReadLockedError, DuckDBStore
from app.core.storage.sqlite_store import SQLiteStore
from tests.support.seed import CURRENT_TIMESTAMP, Seed
from tests.support.seed_sqlite import SeedSqlite

COLUMNS = [
    "stock_code",
    {"field": "pe_ttm", "rank_mode": "market_rank"},
    {"field": "revenue_cagr", "cagr_years": 5},
]
RESULT_FIELDS = ["stock_code", "pe_ttm_market_rank", "revenue_cagr5"]
RULE = {
    "conditions": {"logic": "AND", "rules": [{"field": "pe_ttm", "op": ">", "value": 0}]},
    "columns": COLUMNS,
}


@pytest.fixture(autouse=True)
def _clean_read_cache():
    read_cache.clear_cache()
    yield
    read_cache.clear_cache()


class _LockedDuck:
    def __init__(self, inner: DuckDBStore) -> None:
        self._inner = inner
        self.db_path = inner.db_path

    def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict]:
        raise DuckDBReadLockedError("fixture lock")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _client(sqlite: SQLiteStore, duck: DuckDBStore | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(screening_api.router)
    app.state.sqlite = sqlite
    app.state.duck = duck
    return TestClient(app)


def _seed_market(duck: DuckDBStore) -> None:
    seed = Seed(duck)
    seed.stocks(
        [("000001", "A"), ("000002", "B")], is_listed=True, csrc_l1="制造业",
        is_st=False, is_suspended=False, listing_date="2000-01-01",
    )
    seed.snapshots([
        {
            "stock_code": code, "report_date": "2025-12-31",
            "calculated_at": CURRENT_TIMESTAMP, "data_version": "fixture",
            "pe_ttm": pe, "revenue_cagr5": cagr,
        }
        for code, pe, cagr in (("000001", 30.0, 0.30), ("000002", 10.0, 0.10))
    ])
    for field, value in (
        ("pe_ttm_market_rank", 2),
        ("revenue_cagr5", 0.30),
        ("custom_metric_market_rank", 2),
    ):
        seed.source_audit(
            "000001", field, report_date="2025-12-31", value=value,
            source="fixture_audit", fetch_batch_id="fixture",
            fetch_time=CURRENT_TIMESTAMP, raw_response_hash="a" * 64, confidence="strict",
        )


def _stub_web_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screening_api, "_require_current_screenability", lambda request: {
        "lock_active": False, "data_as_of": None, "readiness_source": "computed",
    })
    monkeypatch.setattr(screening_api, "_masked_indicator_fields", lambda request: set())


def _stub_cli_stores(
    duck: DuckDBStore, sqlite: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None))
    monkeypatch.setattr(cli_main, "_database_context", lambda initialize=True: (None, duck, sqlite))
    monkeypatch.setattr("app.core.data_quality.screening_readiness", lambda duck, sqlite: {"ready": True})


def test_resolve_locks_normalizes_only_fields_not_saved_columns(sqlite_store: SQLiteStore) -> None:
    locks = screening_api.resolve_rule_indicator_locks(sqlite_store, RULE, {})
    assert locks == {}
    assert RULE["columns"] == COLUMNS


def test_web_post_put_and_get_preserve_object_columns(sqlite_store: SQLiteStore) -> None:
    client = _client(sqlite_store)
    saved = client.post(
        "/api/screening/rules/save", json={"name": "对象列契约", "rule_json": RULE},
    )
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    assert client.get(f"/api/screening/rules/{rule_id}").json()["rule_json"] == RULE

    updated_rule = dict(RULE)
    updated_rule["columns"] = list(reversed(COLUMNS))
    updated = client.put(
        f"/api/screening/rules/{rule_id}",
        json={"rule_json": updated_rule, "expected_version": 1},
    )
    assert updated.status_code == 200, updated.text
    listed = client.get("/api/screening/rules").json()["rules"]
    assert listed[0]["rule_json"] == updated_rule


def test_cli_save_preserves_object_columns(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_main, "_sqlite_store", lambda: sqlite_store)
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None), raising=True)
    cli_main.screening_create("CLI 对象列契约", json.dumps(RULE, ensure_ascii=False))
    assert json.loads(capsys.readouterr().out)["result"]["error_code"] is None
    row = sqlite_store.query("SELECT rule_json FROM screening_rules WHERE name = ?", ["CLI 对象列契约"])[0]
    assert json.loads(row["rule_json"]) == RULE


def test_web_run_override_retains_objects_for_engine_and_run_record(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    client = _client(sqlite_store, duckdb_store)
    saved = client.post("/api/screening/rules/save", json={"name": "真运行", "rule_json": RULE})
    rule_id = saved.json()["rule_id"]
    response = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0, "columns": COLUMNS,
    })
    assert response.status_code == 200, response.text
    by_code = {row["stock_code"]: row for row in response.json()["results"]}
    assert by_code["000001"]["pe_ttm_market_rank"] == 2
    assert by_code["000002"]["pe_ttm_market_rank"] == 1
    assert by_code["000001"]["revenue_cagr5"] == 0.30
    run_id = response.json()["run_id"]
    run_row = sqlite_store.query("SELECT columns_json FROM screening_runs WHERE run_id = ?", [run_id])[0]
    assert json.loads(run_row["columns_json"]) == RESULT_FIELDS
    assert client.get(f"/api/screening/rules/{rule_id}").json()["rule_json"]["columns"] == COLUMNS

    web_saved = client.post("/api/screening/save", json={
        "title": "web 对象列导出", "run_id": run_id, "columns": COLUMNS,
    })
    assert web_saved.status_code == 200, web_saved.text
    web_result_id = web_saved.json()["result_id"]
    saved_columns = sqlite_store.query(
        "SELECT columns_json FROM screening_results WHERE id = ?", [web_result_id],
    )[0]["columns_json"]
    assert json.loads(saved_columns) == RESULT_FIELDS
    csv_response = client.post("/api/screening/export_csv", json={"result_id": web_result_id})
    assert csv_response.status_code == 200, csv_response.text
    csv_rows = list(csv.reader(io.StringIO(csv_response.json()["csv"])))
    assert csv_rows[0][:3] == RESULT_FIELDS
    assert "_field_provenance" in csv_rows[0]
    assert csv_rows[1][1] == "2"
    assert csv_rows[1][2] == "0.3"
    provenance = json.loads(csv_rows[1][csv_rows[0].index("_field_provenance")])
    assert provenance["pe_ttm_market_rank"]["source"] == "fixture_audit"
    assert provenance["revenue_cagr5"]["source"] == "fixture_audit"

    # 同一份规则也走真实 CLI engine → run → save → export，字段口径不分叉。
    _stub_cli_stores(duckdb_store, sqlite_store, monkeypatch)
    cli_main.screening_run(
        rule_id, version=1, min_years=0,
        include_st=False, include_suspended=False, strict_only=False,
    )
    cli_run = json.loads(capsys.readouterr().out)["result"]["data"]
    cli_main.screening_save("cli 对象列导出", cli_run["run_id"])
    cli_result_id = json.loads(capsys.readouterr().out)["result"]["data"]["result_id"]
    row = sqlite_store.query("SELECT columns_json FROM screening_results WHERE id = ?", [cli_result_id])[0]
    assert json.loads(row["columns_json"]) == RESULT_FIELDS
    # 旧版遗留的对象 columns_json 也不许在导出/溯源处崩溃。
    sqlite_store.execute("UPDATE screening_results SET columns_json = ? WHERE id = ?", [json.dumps(COLUMNS), cli_result_id])
    output_path = tmp_path / "objects.csv"
    cli_main.screening_export_csv(cli_result_id, str(output_path))
    exported = list(csv.reader(output_path.read_text(encoding="utf-8-sig").splitlines()))
    assert exported[0][:3] == RESULT_FIELDS
    assert exported[1][1] == "2"


def test_web_invalid_object_column_is_readable_400_not_500(sqlite_store: SQLiteStore) -> None:
    client = _client(sqlite_store)
    invalid = dict(RULE)
    invalid["columns"] = [{"rank_mode": "market_rank"}]
    response = client.post("/api/screening/rules/save", json={"name": "坏列", "rule_json": invalid})
    assert response.status_code == 400, response.text
    assert "缺少 field" in response.json()["detail"]


@pytest.mark.parametrize(
    ("columns", "message"),
    [
        ([{"rank_mode": "market_rank"}], "缺少 field"),
        ([{"field": "pe_ttm", "rank_mode": 123}], "rank_mode 必须是非空字符串"),
        ([{"field": "pe_ttm", "rank_mode": []}], "rank_mode 必须是非空字符串"),
        ([{"field": "pe_ttm", "rank_mode": None}], "rank_mode 必须是非空字符串"),
        ([{"field": "revenue_cagr5", "rank_mode": "market_rank"}], "不支持排名口径"),
    ],
)
def test_real_run_route_returns_400_for_invalid_column_objects(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch, columns: list[dict], message: str,
) -> None:
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    client = _client(sqlite_store, duckdb_store)
    saved = client.post("/api/screening/rules/save", json={"name": "run 边界", "rule_json": RULE})
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    response = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0, "columns": columns,
    })
    assert response.status_code == 400, response.text
    assert message in response.json()["detail"]
    assert sqlite_store.query("SELECT COUNT(*) AS count FROM screening_runs")[0]["count"] == 0


def test_cli_save_uses_web_published_fields_and_current_lock(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    sqlite_store.execute(
        "INSERT INTO dsl_expressions "
        "(name, version, expression_text, ast_json, status, content_hash) "
        "VALUES ('custom_metric', 1, 'pe_ttm', '{}', 'published', 'hash-current')",
    )
    rule = {"columns": ["stock_code", {"field": "custom_metric"}]}
    monkeypatch.setattr(cli_main, "_sqlite_store", lambda: sqlite_store)
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None))
    cli_main.screening_create("CLI 已发布 DSL", json.dumps(rule))
    response = json.loads(capsys.readouterr().out)["result"]
    assert response["error_code"] is None, response
    row = sqlite_store.query(
        "SELECT rule_json, locked_indicators FROM screening_rules WHERE name = 'CLI 已发布 DSL'",
    )[0]
    assert json.loads(row["rule_json"]) == rule
    assert json.loads(row["locked_indicators"]) == {
        "custom_metric": {"version": 1, "content_hash": "hash-current"},
    }


def test_published_custom_rank_result_locks_and_runs_web_and_cli(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """对象列以 DSL 基名锁 artifact，以 canonical 排名字段执行并记录元数据。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    SeedSqlite(sqlite_store).dsl_expression(
        "custom_metric", 2, "pe_ttm", status="published",
        description="rankable custom metric", direction="higher_is_better",
        historical_capable=False, content_hash="hash-custom-rank",
    )
    artifact = {"custom_metric": {"version": 2, "content_hash": "hash-custom-rank"}}
    rule = {
        "conditions": RULE["conditions"],
        "columns": ["stock_code", {"field": "custom_metric", "rank_mode": "market_rank"}],
    }
    client = _client(sqlite_store, duckdb_store)
    saved = client.post("/api/screening/rules/save", json={"name": "Web DSL 排名列", "rule_json": rule})
    assert saved.status_code == 200, saved.text
    web_rule_id = saved.json()["rule_id"]
    stored_locks = json.loads(sqlite_store.query(
        "SELECT locked_indicators FROM screening_rules WHERE id = ?", [web_rule_id],
    )[0]["locked_indicators"])
    web_run = client.post("/api/screening/run", json={
        "rule_id": web_rule_id, "rule_version": saved.json()["version"], "min_listing_years": 0,
    })
    # 修复前这里同时显示 `{}` 与 400 unknown result field，钉住完整事故链。
    assert (stored_locks, web_run.status_code, web_run.json().get("detail")) == (artifact, 200, None)
    web_data = web_run.json()
    assert web_data["locked_indicators"] == artifact
    assert {row["stock_code"]: row["custom_metric_market_rank"] for row in web_data["results"]} == {
        "000001": 2, "000002": 1,
    }
    web_run_row = sqlite_store.query(
        "SELECT columns_json, confidence_summary FROM screening_runs WHERE run_id = ?",
        [web_data["run_id"]],
    )[0]
    assert json.loads(web_run_row["columns_json"]) == ["stock_code", "custom_metric_market_rank"]
    assert json.loads(web_run_row["confidence_summary"])["locked_indicators"] == artifact
    assert client.get(f"/api/screening/rules/{web_rule_id}").json()["rule_json"] == rule

    monkeypatch.setattr(cli_main, "_sqlite_store", lambda: sqlite_store)
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None))
    cli_main.screening_create("CLI DSL 排名列", json.dumps(rule, ensure_ascii=False))
    cli_saved = json.loads(capsys.readouterr().out)["result"]
    assert cli_saved["error_code"] is None, cli_saved
    cli_rule_row = sqlite_store.query(
        "SELECT id, version, rule_json, locked_indicators FROM screening_rules WHERE name = 'CLI DSL 排名列'",
    )[0]
    assert json.loads(cli_rule_row["locked_indicators"]) == artifact
    assert json.loads(cli_rule_row["rule_json"]) == rule

    _stub_cli_stores(duckdb_store, sqlite_store, monkeypatch)
    cli_main.screening_run(
        cli_rule_row["id"], version=cli_rule_row["version"], min_years=0,
        include_st=False, include_suspended=False, strict_only=False,
    )
    cli_run = json.loads(capsys.readouterr().out)["result"]["data"]
    assert cli_run["locked_indicators"] == artifact
    assert {row["stock_code"]: row["custom_metric_market_rank"] for row in cli_run["results"]} == {
        "000001": 2, "000002": 1,
    }
    cli_run_row = sqlite_store.query(
        "SELECT columns_json, confidence_summary FROM screening_runs WHERE run_id = ?",
        [cli_run["run_id"]],
    )[0]
    assert json.loads(cli_run_row["columns_json"]) == ["stock_code", "custom_metric_market_rank"]
    assert json.loads(cli_run_row["confidence_summary"])["locked_indicators"] == artifact


def test_web_override_adds_current_custom_rank_lock_for_run_export_and_cache(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空基础锁的运行覆盖列必须引入当前 DSL artifact，且不得回写规则。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "custom_metric", 1, "pe_ttm", status="published", content_hash="hash-custom-v1",
    )
    seed.dsl_expression(
        "custom_metric", 2, "pe_ttm", status="published", content_hash="hash-custom-v2",
    )
    artifact = {"custom_metric": {"version": 2, "content_hash": "hash-custom-v2"}}
    client = _client(sqlite_store, duckdb_store)
    saved = client.post(
        "/api/screening/rules/save",
        json={"name": "覆盖列引入当前锁", "rule_json": {"columns": ["stock_code"]}},
    )
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    before = client.get(f"/api/screening/rules/{rule_id}").json()
    assert before["locked_indicators"] == {}
    columns = ["stock_code", {"field": "custom_metric", "rank_mode": "market_rank"}]
    payload = {
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0, "columns": columns,
    }

    response = client.post("/api/screening/run", json=payload)

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["locked_indicators"] == artifact
    assert {row["stock_code"]: row["custom_metric_market_rank"] for row in data["results"]} == {
        "000001": 2, "000002": 1,
    }
    run_row = sqlite_store.query(
        "SELECT columns_json, confidence_summary FROM screening_runs WHERE run_id = ?",
        [data["run_id"]],
    )[0]
    confidence = json.loads(run_row["confidence_summary"])
    assert json.loads(run_row["columns_json"]) == ["stock_code", "custom_metric_market_rank"]
    assert confidence["locked_indicators"] == artifact
    assert confidence["total"] == 2
    assert confidence["strict_only"] is False

    saved_result = client.post(
        "/api/screening/save", json={"title": "覆盖列溯源", "run_id": data["run_id"]},
    )
    assert saved_result.status_code == 200, saved_result.text
    exported = client.post(
        "/api/screening/export_csv", json={"result_id": saved_result.json()["result_id"]},
    )
    assert exported.status_code == 200, exported.text
    rows = list(csv.reader(io.StringIO(exported.json()["csv"])))
    assert json.loads(rows[1][rows[0].index("_locked_indicators")]) == artifact
    provenance = json.loads(rows[1][rows[0].index("_field_provenance")])
    assert provenance["custom_metric_market_rank"]["source"] == "fixture_audit"

    # 同 artifact 的锁窗口可以回放；发布后 fingerprint 必须变化，禁止回放 v2。
    locked_client = _client(sqlite_store, _LockedDuck(duckdb_store))
    replayed = locked_client.post("/api/screening/run", json=payload)
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["served_from"] == "cache"
    assert replayed.json()["locked_indicators"] == artifact
    seed.dsl_expression(
        "custom_metric", 3, "pe_ttm * 2", status="published", content_hash="hash-custom-v3",
    )
    stale = locked_client.post("/api/screening/run", json=payload)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["reason_code"] == "data_update_in_progress"
    assert client.get(f"/api/screening/rules/{rule_id}").json() == before


def test_web_override_preserves_old_condition_lock_and_drops_removed_column_lock(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "custom_metric", 1, "pe_ttm", status="published", content_hash="hash-old",
    )
    client = _client(sqlite_store, duckdb_store)
    condition_rule = {
        "conditions": {"logic": "AND", "rules": [
            {"field": "custom_metric", "op": ">", "value": 0},
        ]},
        "columns": ["stock_code", {"field": "custom_metric"}],
    }
    condition_saved = client.post(
        "/api/screening/rules/save", json={"name": "保留条件旧锁", "rule_json": condition_rule},
    ).json()
    column_saved = client.post("/api/screening/rules/save", json={
        "name": "删除唯一锁列",
        "rule_json": {"columns": ["stock_code", {"field": "custom_metric"}]},
    }).json()
    old_artifact = {"custom_metric": {"version": 1, "content_hash": "hash-old"}}
    seed.dsl_expression(
        "custom_metric", 2, "-pe_ttm", status="published", content_hash="hash-new",
    )

    condition_run = client.post("/api/screening/run", json={
        "rule_id": condition_saved["rule_id"], "rule_version": 1, "min_listing_years": 0,
        "columns": ["stock_code", {"field": "pe_ttm", "rank_mode": "market_rank"}],
    })
    assert condition_run.status_code == 200, condition_run.text
    assert condition_run.json()["total"] == 2
    assert condition_run.json()["locked_indicators"] == old_artifact

    column_run = client.post("/api/screening/run", json={
        "rule_id": column_saved["rule_id"], "rule_version": 1, "min_listing_years": 0,
        "columns": ["stock_code"],
    })
    assert column_run.status_code == 200, column_run.text
    assert column_run.json()["locked_indicators"] == {}
    for rule_id, original in ((condition_saved["rule_id"], condition_rule),):
        current = client.get(f"/api/screening/rules/{rule_id}").json()
        assert current["rule_json"] == original
        assert current["locked_indicators"] == old_artifact
    removed = client.get(f"/api/screening/rules/{column_saved['rule_id']}").json()
    assert removed["locked_indicators"] == old_artifact


def test_cli_audit_normalizes_historical_object_columns(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    historical = {
        "conditions": {"logic": "AND", "rules": [
            {"field": "ttm_dividend_yield", "op": ">", "value": 1},
        ]},
        "sort": [{"field": "period_return", "direction": "desc"}],
        "columns": ["stock_code", {"field": "turnover_rate"}],
    }
    SeedSqlite(sqlite_store).screening_rule(
        "历史对象列", 1, json.dumps(historical), created_at="2026-08-13T08:00:00",
    )
    SeedSqlite(sqlite_store).screening_rule(
        "截止后规则", 1, json.dumps(historical), created_at="2026-08-15T08:00:00",
    )
    monkeypatch.setattr(cli_main, "_sqlite_store", lambda initialize=True: sqlite_store)

    cli_main.screening_audit_legacy_unit_rules()

    response = json.loads(capsys.readouterr().out)["result"]
    assert response["error_code"] is None
    assert response["data"]["affected_rule_count"] == 1
    assert response["data"]["rules"][0]["name"] == "历史对象列"
    assert response["data"]["rules"][0]["legacy_unit_fields"] == [
        "period_return", "ttm_dividend_yield", "turnover_rate",
    ]


def test_cli_rejects_non_string_rank_mode(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_main, "_sqlite_store", lambda: sqlite_store)
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None))
    rule = {"columns": [{"field": "pe_ttm", "rank_mode": 123}]}
    cli_main.screening_create("CLI 非法 rank_mode", json.dumps(rule))
    response = json.loads(capsys.readouterr().out)["result"]
    assert response["error_code"] == "E001"
    assert "rank_mode 必须是非空字符串" in response["error_message"]
    assert sqlite_store.query("SELECT COUNT(*) AS count FROM screening_rules")[0]["count"] == 0
