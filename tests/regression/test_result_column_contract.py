"""reports/211：合法结果列（对象 / 历史扁平 scalar）必须跨 Web/CLI/运行入口保持语义。"""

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


def _client(
    sqlite: SQLiteStore,
    duck: DuckDBStore | None = None,
    *,
    raise_server_exceptions: bool = True,
) -> TestClient:
    app = FastAPI()
    app.include_router(screening_api.router)
    app.state.sqlite = sqlite
    app.state.duck = duck
    # 默认与既有用例一致（真异常直接炸出来）；"坏形状必须 400 不得 500"的
    # 用例要关掉它，才能观察到真实的 HTTP 500 而不是测试端抛 TypeError。
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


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


def test_cli_save_locks_flat_scalar_rank_reference(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 保存与 Web 共用同一锁解析：扁平 scalar 排名列同样锁到已发布基名。"""
    sqlite_store.execute(
        "INSERT INTO dsl_expressions "
        "(name, version, expression_text, ast_json, status, content_hash) "
        "VALUES ('custom_metric', 2, 'pe_ttm', '{}', 'published', 'hash-current')",
    )
    rule = {"columns": ["stock_code", "custom_metric_market_rank"]}
    monkeypatch.setattr(cli_main, "_sqlite_store", lambda: sqlite_store)
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None))
    cli_main.screening_create("CLI 扁平排名列", json.dumps(rule))
    response = json.loads(capsys.readouterr().out)["result"]
    assert response["error_code"] is None, response
    row = sqlite_store.query(
        "SELECT rule_json, locked_indicators FROM screening_rules WHERE name = ?",
        ["CLI 扁平排名列"],
    )[0]
    assert json.loads(row["rule_json"]) == rule
    assert json.loads(row["locked_indicators"]) == {
        "custom_metric": {"version": 2, "content_hash": "hash-current"},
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


def test_web_flat_scalar_rank_references_cover_condition_sort_and_columns(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扁平 scalar（`custom_metric_market_rank`）在条件/排序/结果列走同一条 artifact 身份解析。

    历史规则与前端旧 payload 会把排名口径存成已经展开的字符串；保存校验按
    `_rank_base_for` 接受它，因此锁解析必须把「识别出的排名后缀 + 真正已发布的
    基名」解析成同一个 artifact，否则存得下、跑不起（locked_indicators={} + 400）。
    """
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    SeedSqlite(sqlite_store).dsl_expression(
        "custom_metric", 2, "pe_ttm", status="published",
        description="rankable custom metric", direction="higher_is_better",
        historical_capable=False, content_hash="hash-custom-v2",
    )
    artifact = {"custom_metric": {"version": 2, "content_hash": "hash-custom-v2"}}
    rule = {
        "conditions": {"logic": "AND", "rules": [
            {"field": "custom_metric_market_rank", "op": ">=", "value": 1},
        ]},
        "sort": [{"field": "custom_metric_market_rank", "direction": "desc"}],
        "columns": ["stock_code", "custom_metric_market_rank"],
    }
    client = _client(sqlite_store, duckdb_store)
    saved = client.post(
        "/api/screening/rules/save", json={"name": "扁平排名 scalar", "rule_json": rule},
    )
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    stored = sqlite_store.query(
        "SELECT rule_json, locked_indicators FROM screening_rules WHERE id = ?", [rule_id],
    )[0]
    assert json.loads(stored["rule_json"]) == rule
    assert json.loads(stored["locked_indicators"]) == artifact

    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
    })
    assert run.status_code == 200, run.text
    data = run.json()
    assert data["locked_indicators"] == artifact
    assert [(row["stock_code"], row["custom_metric_market_rank"]) for row in data["results"]] == [
        ("000001", 2), ("000002", 1),
    ]
    run_row = sqlite_store.query(
        "SELECT columns_json, confidence_summary FROM screening_runs WHERE run_id = ?",
        [data["run_id"]],
    )[0]
    assert json.loads(run_row["columns_json"]) == ["stock_code", "custom_metric_market_rank"]
    assert json.loads(run_row["confidence_summary"])["locked_indicators"] == artifact
    # CSV 头/锁元数据/字段溯源与对象列同一条运行冻结数据源，不另算一套。
    saved_result = client.post(
        "/api/screening/save", json={"title": "扁平排名导出", "run_id": data["run_id"]},
    )
    assert saved_result.status_code == 200, saved_result.text
    exported = client.post(
        "/api/screening/export_csv", json={"result_id": saved_result.json()["result_id"]},
    )
    assert exported.status_code == 200, exported.text
    csv_rows = list(csv.reader(io.StringIO(exported.json()["csv"])))
    assert csv_rows[0][:2] == ["stock_code", "custom_metric_market_rank"]
    assert json.loads(csv_rows[1][csv_rows[0].index("_locked_indicators")]) == artifact
    provenance = json.loads(csv_rows[1][csv_rows[0].index("_field_provenance")])
    assert provenance["custom_metric_market_rank"]["source"] == "fixture_audit"
    # 保存的 raw rule 不被 normalize/加锁偷偷改写。
    assert client.get(f"/api/screening/rules/{rule_id}").json()["rule_json"] == rule


def test_web_run_resolves_missing_legacy_lock_and_never_replays_stale_artifact(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """修复前保存的合法空锁规则：运行时解析当前 artifact，且不沿用空锁旧缓存。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "custom_metric", 2, "pe_ttm", status="published", content_hash="hash-v2",
    )
    legacy_rule = {"columns": ["stock_code", "custom_metric_market_rank"]}
    seed.screening_rule("历史空锁规则", 1, json.dumps(legacy_rule))
    rule_id = sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["历史空锁规则"],
    )[0]["id"]
    client = _client(sqlite_store, duckdb_store)
    payload = {"rule_id": rule_id, "rule_version": 1, "min_listing_years": 0}

    first = client.post("/api/screening/run", json=payload)
    assert first.status_code == 200, first.text
    first_data = first.json()
    artifact_v2 = {"custom_metric": {"version": 2, "content_hash": "hash-v2"}}
    assert first_data["locked_indicators"] == artifact_v2
    assert {row["stock_code"]: row["custom_metric_market_rank"] for row in first_data["results"]} == {
        "000001": 2, "000002": 1,
    }

    seed.dsl_expression(
        "custom_metric", 3, "-pe_ttm", status="published", content_hash="hash-v3",
    )
    second = client.post("/api/screening/run", json=payload)
    assert second.status_code == 200, second.text
    second_data = second.json()
    artifact_v3 = {"custom_metric": {"version": 3, "content_hash": "hash-v3"}}
    # 空锁旧键（修复前那次失败/旧 artifact）不得回放 v2：键里必须有解析出的锁。
    assert second_data["served_from"] == "live"
    assert second_data["locked_indicators"] == artifact_v3
    assert {row["stock_code"]: row["custom_metric_market_rank"] for row in second_data["results"]} == {
        "000001": 1, "000002": 2,
    }
    # 运行时解析出的锁只进本次运行，已保存规则（含空锁）保持原样。
    stored = client.get(f"/api/screening/rules/{rule_id}").json()
    assert stored["rule_json"] == legacy_rule
    assert stored["locked_indicators"] == {}


def test_web_override_with_flat_scalar_rank_locks_current_artifact_only(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行覆盖传入扁平 scalar 排名列：引入当前 artifact 锁，但不得回写规则。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "custom_metric", 1, "pe_ttm", status="published", content_hash="hash-old",
    )
    seed.dsl_expression(
        "custom_metric", 2, "pe_ttm", status="published", content_hash="hash-v2",
    )
    artifact = {"custom_metric": {"version": 2, "content_hash": "hash-v2"}}
    client = _client(sqlite_store, duckdb_store)
    saved = client.post(
        "/api/screening/rules/save",
        json={"name": "覆盖扁平排名列", "rule_json": {"columns": ["stock_code"]}},
    )
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    before = client.get(f"/api/screening/rules/{rule_id}").json()
    assert before["locked_indicators"] == {}

    response = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
        "columns": ["stock_code", "custom_metric_market_rank"],
    })
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["locked_indicators"] == artifact
    assert {row["stock_code"]: row["custom_metric_market_rank"] for row in data["results"]} == {
        "000001": 2, "000002": 1,
    }
    assert client.get(f"/api/screening/rules/{rule_id}").json() == before


def test_web_literal_published_rank_named_field_is_not_reinterpreted(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整 raw 名本身就是已发布指标时 literal 优先，不再拆成 base+排名后缀。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    SeedSqlite(sqlite_store).dsl_expression(
        "pe_ttm_market_rank", 1, "-pe_ttm", status="published", content_hash="hash-literal",
    )
    literal_artifact = {
        "pe_ttm_market_rank": {"version": 1, "content_hash": "hash-literal"},
    }
    rule = {"columns": ["stock_code", "pe_ttm_market_rank"]}
    client = _client(sqlite_store, duckdb_store)
    saved = client.post(
        "/api/screening/rules/save", json={"name": "literal 排名名", "rule_json": rule},
    )
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    stored = sqlite_store.query(
        "SELECT locked_indicators FROM screening_rules WHERE id = ?", [rule_id],
    )[0]
    assert json.loads(stored["locked_indicators"]) == literal_artifact

    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
    })
    assert run.status_code == 200, run.text
    data = run.json()
    assert data["locked_indicators"] == literal_artifact
    assert {row["stock_code"]: row["pe_ttm_market_rank"] for row in data["results"]} == {
        "000001": -30.0, "000002": -10.0,
    }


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


def test_native_rank_named_artifact_does_not_replace_legacy_derived_lock(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已存 `foo` 派生锁是身份证据：后来发布的 native `foo_market_rank` 不能顶替它。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "foo", 1, "pe_ttm", status="published", content_hash="hash-foo-v1",
    )
    legacy_rule = {"columns": ["stock_code", "foo_market_rank"]}
    seed.screening_rule(
        "旧派生锁", 1, json.dumps(legacy_rule),
        locked_indicators=json.dumps({
            "foo": {"version": 1, "content_hash": "hash-foo-v1"},
        }),
    )
    rule_id = int(sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["旧派生锁"],
    )[0]["id"])
    # 后来才发布同名 native artifact，并把 foo 升到 v2：若实现错误地按
    # literal-first / 当前最新版解析，名次会翻转或读到 -30/-10 的原生值。
    seed.dsl_expression(
        "foo_market_rank", 1, "-pe_ttm", status="published",
        content_hash="hash-native-v1",
    )
    seed.dsl_expression(
        "foo", 2, "-pe_ttm", status="published", content_hash="hash-foo-v2",
    )
    artifact = {"foo": {"version": 1, "content_hash": "hash-foo-v1"}}
    client = _client(sqlite_store, duckdb_store)
    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
    })
    assert run.status_code == 200, run.text
    data = run.json()
    assert data["locked_indicators"] == artifact
    assert {row["stock_code"]: row["foo_market_rank"] for row in data["results"]} == {
        "000001": 2, "000002": 1,
    }
    assert client.get(f"/api/screening/rules/{rule_id}").json()["rule_json"] == legacy_rule

    # 覆盖路径同样必须按 stored `foo` 身份解析（不是同名 native）。
    override = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
        "columns": ["stock_code", "foo_market_rank"],
    })
    assert override.status_code == 200, override.text
    assert override.json()["locked_indicators"] == artifact
    assert {
        row["stock_code"]: row["foo_market_rank"] for row in override.json()["results"]
    } == {"000001": 2, "000002": 1}


def test_native_rank_named_artifact_is_literal_default_without_history(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无历史锁证据时，已发布同名 native 按 literal-first 默认（执行原生表达式）。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "foo", 1, "pe_ttm", status="published", content_hash="hash-foo-v1",
    )
    seed.dsl_expression(
        "foo_market_rank", 1, "-pe_ttm", status="published",
        content_hash="hash-native-v1",
    )
    legacy_rule = {"columns": ["stock_code", "foo_market_rank"]}
    seed.screening_rule("空锁 native 默认", 1, json.dumps(legacy_rule))
    rule_id = int(sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["空锁 native 默认"],
    )[0]["id"])
    artifact = {"foo_market_rank": {"version": 1, "content_hash": "hash-native-v1"}}
    client = _client(sqlite_store, duckdb_store)
    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
    })
    assert run.status_code == 200, run.text
    data = run.json()
    assert data["locked_indicators"] == artifact
    assert {row["stock_code"]: row["foo_market_rank"] for row in data["results"]} == {
        "000001": -30.0, "000002": -10.0,
    }


def test_update_rule_with_derived_lock_keeps_derived_identity(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重存旧规则时，客户端带回来的 `foo` 锁仍把 raw `foo_market_rank` 解析成派生引用。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    seed = SeedSqlite(sqlite_store)
    seed.dsl_expression(
        "foo", 1, "pe_ttm", status="published", content_hash="hash-foo-v1",
    )
    seed.dsl_expression(
        "foo_market_rank", 1, "-pe_ttm", status="published",
        content_hash="hash-native-v1",
    )
    seed.screening_rule("重存规则", 1, json.dumps({"columns": ["stock_code"]}))
    rule_id = int(sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["重存规则"],
    )[0]["id"])
    updated_rule = {"columns": ["stock_code", "foo_market_rank"]}
    artifact = {"foo": {"version": 1, "content_hash": "hash-foo-v1"}}
    client = _client(sqlite_store, duckdb_store)
    updated = client.put(f"/api/screening/rules/{rule_id}", json={
        "rule_json": updated_rule,
        "locked_indicators": artifact,
        "expected_version": 1,
    })
    assert updated.status_code == 200, updated.text
    stored = sqlite_store.query(
        "SELECT rule_json, locked_indicators FROM screening_rules WHERE id = ?", [rule_id],
    )[0]
    assert json.loads(stored["rule_json"]) == updated_rule
    assert json.loads(stored["locked_indicators"]) == artifact
    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 2, "min_listing_years": 0,
    })
    assert run.status_code == 200, run.text
    assert run.json()["locked_indicators"] == artifact
    assert {
        row["stock_code"]: row["foo_market_rank"] for row in run.json()["results"]
    } == {"000001": 2, "000002": 1}


# ─── 保存 / 更新 / CLI 的结构错误契约（I1 终审边界）──────────────────────
#
# 事故：`validate_rule_fields()` 的 `for sort in rule.get("sort", [])` 对
# `sort: null`（以及 int/bool/float）抛 TypeError；嵌套 `rules: null` 同样。
# POST `/rules/save`、PUT `/rules/{id}`、CLI `screening create` 都复用它，
# 于是客户端结构错误变成 HTTP 500 / CLI Traceback（而不是既有 400 / E001）。
#
# 契约（与运行期 `resolve_rule_indicator_locks` / `_collect_rule_fields` 和
# 残留清理 guard 同一份，`test_formal_residue_guard.py` 已把 `{"sort": null}`
# 钉成“解析不了就 fail closed”）：
#   * 缺键 = 没写，是合法默认（`sort` 缺省 / `columns` 缺省或 null）；
#   * 键存在但形状不对 = 客户端输入结构错误 → ValueError → 400 / E001；
#   * 不 broad catch DB/未知运行时异常，也不放宽未知字段 / rank_mode 判定。
_BAD_RULE_SHAPES = [
    # 终审实测会 500 的：sort 非可迭代 / rules 非可迭代。
    pytest.param({"sort": None}, "排序项必须是对象", id="sort-null"),
    pytest.param({"sort": 5}, "排序项必须是对象", id="sort-int"),
    pytest.param({"sort": 1.5}, "排序项必须是对象", id="sort-float"),
    pytest.param({"sort": True}, "排序项必须是对象", id="sort-bool"),
    pytest.param(
        {"conditions": {"logic": "AND", "rules": None}},
        "筛选条件必须是数组",
        id="rules-null",
    ),
    pytest.param(
        {"conditions": {"logic": "AND", "rules": 5}},
        "筛选条件必须是数组",
        id="rules-int",
    ),
    pytest.param(
        {"conditions": {"logic": "AND", "rules": [{"logic": "OR", "rules": None}]}},
        "筛选条件必须是数组",
        id="nested-rules-null",
    ),
    # 形状不对但此前已是 400 的：同样收敛到 validate_rule_fields，确保
    # save/update/CLI 与 /run 报同一句话，而不是各走一条兜底。
    pytest.param({"sort": "pe_ttm"}, "排序项必须是对象", id="sort-string"),
    pytest.param({"sort": {"field": "pe_ttm"}}, "排序项必须是对象", id="sort-object"),
    pytest.param({"sort": [{"field": None}]}, "排序字段必须是字符串", id="sort-field-null"),
    pytest.param({"conditions": None}, "规则节点必须是对象", id="conditions-null"),
    pytest.param({"conditions": []}, "规则节点必须是对象", id="conditions-array"),
    pytest.param({"columns": 5}, "结果列必须是数组", id="columns-int"),
    pytest.param({"columns": {"field": "pe_ttm"}}, "结果列必须是数组", id="columns-object"),
]


@pytest.mark.parametrize(("bad_rule", "message"), _BAD_RULE_SHAPES)
def test_web_save_bad_rule_shape_is_400_and_writes_nothing(
    sqlite_store: SQLiteStore, bad_rule: dict[str, Any], message: str,
) -> None:
    """坏结构必须是 400；校验发生在事务之前，不能落半条规则（也不能 500）。"""
    client = _client(sqlite_store, raise_server_exceptions=False)
    response = client.post(
        "/api/screening/rules/save",
        json={"name": "坏结构合同", "rule_json": bad_rule},
    )
    assert response.status_code == 400, response.text
    assert message in response.json()["detail"]
    assert sqlite_store.query(
        "SELECT COUNT(*) AS count FROM screening_rules",
    )[0]["count"] == 0


@pytest.mark.parametrize(("bad_rule", "message"), _BAD_RULE_SHAPES)
def test_web_put_bad_rule_shape_is_400_and_keeps_old_rule(
    sqlite_store: SQLiteStore, bad_rule: dict[str, Any], message: str,
) -> None:
    """PUT 坏结构必须 400，且不改版本/规则体/锁（先校验后写库）。"""
    client = _client(sqlite_store, raise_server_exceptions=False)
    saved = client.post(
        "/api/screening/rules/save", json={"name": "待更新", "rule_json": RULE},
    )
    assert saved.status_code == 200, saved.text
    rule_id = saved.json()["rule_id"]
    response = client.put(
        f"/api/screening/rules/{rule_id}",
        json={"rule_json": bad_rule, "expected_version": 1},
    )
    assert response.status_code == 400, response.text
    assert message in response.json()["detail"]
    stored = client.get(f"/api/screening/rules/{rule_id}").json()
    assert stored["version"] == 1
    assert stored["rule_json"] == RULE
    assert stored["locked_indicators"] == {}


def test_web_put_bad_shape_keeps_old_frozen_lock_immutable(
    sqlite_store: SQLiteStore,
) -> None:
    """坏结构在锁解析之前就拒绝：客户端带回的旧 immutable 锁不得被刷新/写掉。"""
    SeedSqlite(sqlite_store).dsl_expression(
        "foo", 1, "pe_ttm", status="published", content_hash="hash-foo-v1",
    )
    client = _client(sqlite_store, raise_server_exceptions=False)
    rule = {"columns": ["stock_code", "foo_market_rank"]}
    saved = client.post(
        "/api/screening/rules/save", json={"name": "冻结锁", "rule_json": rule},
    )
    assert saved.status_code == 200, saved.text
    artifact = {"foo": {"version": 1, "content_hash": "hash-foo-v1"}}
    response = client.put(
        f"/api/screening/rules/{saved.json()['rule_id']}",
        json={
            "rule_json": {"sort": None},
            "locked_indicators": artifact,
            "expected_version": 1,
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "排序项必须是对象"
    stored = sqlite_store.query(
        "SELECT version, rule_json, locked_indicators FROM screening_rules WHERE id = ?",
        [saved.json()["rule_id"]],
    )[0]
    assert stored["version"] == 1
    assert json.loads(stored["rule_json"]) == rule
    assert json.loads(stored["locked_indicators"]) == artifact


@pytest.mark.parametrize(
    ("raw_rule", "message"),
    [
        pytest.param("null", "规则必须是对象", id="null"),
        pytest.param("[]", "规则必须是对象", id="array"),
        pytest.param("42", "规则必须是对象", id="number"),
        pytest.param('{"sort": null}', "排序项必须是对象", id="sort-null"),
        pytest.param(
            '{"conditions": {"logic": "AND", "rules": null}}',
            "筛选条件必须是数组",
            id="rules-null",
        ),
        pytest.param(
            '{"columns": {"field": "pe_ttm"}}', "结果列必须是数组",
            id="columns-object",
        ),
    ],
)
def test_cli_save_bad_rule_shape_is_e001_and_writes_nothing(
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_rule: str,
    message: str,
) -> None:
    """CLI 与 Web 共用 `_validated_rule_payload`：坏结构给 E001，不得喷 Traceback。"""
    monkeypatch.setattr(cli_main, "_sqlite_store", lambda: sqlite_store)
    monkeypatch.setattr("app.core.config.Config.load", classmethod(lambda cls: None))
    cli_main.screening_create("CLI 坏结构", raw_rule)
    response = json.loads(capsys.readouterr().out)["result"]
    assert response["error_code"] == "E001"
    assert message in response["error_message"]
    assert sqlite_store.query(
        "SELECT COUNT(*) AS count FROM screening_rules",
    )[0]["count"] == 0


@pytest.mark.parametrize(
    "rule",
    [
        pytest.param({}, id="all-missing"),
        pytest.param({"conditions": {"logic": "AND", "rules": []}}, id="empty-conditions"),
        pytest.param(
            {"conditions": {"logic": "AND", "rules": []}, "sort": []}, id="empty-sort",
        ),
        pytest.param(
            {"conditions": {"logic": "AND", "rules": []}, "columns": None},
            id="nullable-columns",
        ),
    ],
)
def test_web_save_keeps_legal_defaults_and_nullable_columns(
    sqlite_store: SQLiteStore, rule: dict[str, Any],
) -> None:
    """缺键 / 空 sort / 显式 null columns 是既有合法缺省，不能被新守卫误拒。"""
    client = _client(sqlite_store)
    response = client.post(
        "/api/screening/rules/save", json={"name": "合法缺省", "rule_json": rule},
    )
    assert response.status_code == 200, response.text
    rule_id = response.json()["rule_id"]
    assert client.get(f"/api/screening/rules/{rule_id}").json()["rule_json"] == rule


def test_saved_null_columns_runs_like_missing_columns(
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`columns: null` 被合同定义为空列（normalize_columns(None) == []）：

    save 接受、运行结果与“缺 columns 键”完全一致，且 raw rule 不被规范化改写。
    """
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    conditions = {"logic": "AND", "rules": [{"field": "pe_ttm", "op": ">", "value": 0}]}
    missing_rule = {"conditions": conditions}
    null_rule = {"conditions": conditions, "columns": None}
    client = _client(sqlite_store, duckdb_store)
    missing = client.post(
        "/api/screening/rules/save", json={"name": "缺 columns", "rule_json": missing_rule},
    )
    nulls = client.post(
        "/api/screening/rules/save", json={"name": "null columns", "rule_json": null_rule},
    )
    assert (missing.status_code, nulls.status_code) == (200, 200)
    missing_run = client.post("/api/screening/run", json={
        "rule_id": missing.json()["rule_id"], "rule_version": 1, "min_listing_years": 0,
    })
    null_run = client.post("/api/screening/run", json={
        "rule_id": nulls.json()["rule_id"], "rule_version": 1, "min_listing_years": 0,
    })
    assert (missing_run.status_code, null_run.status_code) == (200, 200), (
        missing_run.text, null_run.text,
    )
    assert null_run.json()["results"] == missing_run.json()["results"]
    assert client.get(
        f"/api/screening/rules/{nulls.json()['rule_id']}",
    ).json()["rule_json"] == null_rule


@pytest.mark.parametrize(
    ("bad_rule", "message"),
    [
        pytest.param({"sort": None}, "排序项必须是对象", id="sort-null"),
        pytest.param(
            {"conditions": {"logic": "AND", "rules": None}},
            "筛选条件必须是数组",
            id="rules-null",
        ),
        pytest.param({"conditions": None}, "规则节点必须是对象", id="conditions-null"),
        pytest.param({"columns": 5}, "结果列必须是数组", id="columns-int"),
    ],
)
def test_save_and_run_reject_the_same_bad_rule_shapes(
    sqlite_store: SQLiteStore, bad_rule: dict[str, Any], message: str,
) -> None:
    """save 与 /run 对同一坏形状必须同状态码同文案（能存不能跑的反向断言）。"""
    client = _client(sqlite_store)
    saved = client.post(
        "/api/screening/rules/save", json={"name": "坏结构对照", "rule_json": bad_rule},
    )
    assert saved.status_code == 400, saved.text
    assert saved.json()["detail"] == message
    SeedSqlite(sqlite_store).screening_rule("历史坏结构", 1, json.dumps(bad_rule))
    rule_id = int(sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["历史坏结构"],
    )[0]["id"])
    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
    })
    assert run.status_code == 400, run.text
    assert run.json()["detail"] == message


def test_save_and_run_reject_null_sort_field(
    duckdb_store: DuckDBStore,
    sqlite_store: SQLiteStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`{"field": null}` 是 sort 元素坏形状：save 与真引擎 /run 都 400（不是能存不能跑）。"""
    _seed_market(duckdb_store)
    _stub_web_gate(monkeypatch)
    bad_rule = {
        "conditions": {"logic": "AND", "rules": []},
        "sort": [{"field": None}],
    }
    client = _client(sqlite_store, duckdb_store)
    saved = client.post(
        "/api/screening/rules/save", json={"name": "空排序字段", "rule_json": bad_rule},
    )
    assert saved.status_code == 400, saved.text
    assert saved.json()["detail"] == "排序字段必须是字符串"
    SeedSqlite(sqlite_store).screening_rule("历史空排序字段", 1, json.dumps(bad_rule))
    rule_id = int(sqlite_store.query(
        "SELECT id FROM screening_rules WHERE name = ?", ["历史空排序字段"],
    )[0]["id"])
    run = client.post("/api/screening/run", json={
        "rule_id": rule_id, "rule_version": 1, "min_listing_years": 0,
    })
    assert run.status_code == 400, run.text
    assert run.json()["detail"] == "排序字段必须是字符串"
