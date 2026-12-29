"""行业研究 API 只读 DB 数据源回归（2026-12-29 phase2）

守住：
1. 正式库 `backtest.industry_panel_history` + `industry_panel_manifest`（同一写入契约）只读重建
   artifact 核心后，与 artifact 模式在 query 语义上完全等价（metric/top/industry/阈值/方向）；
   overview/year 核心字段（trust/catalog/scope/limits/coverage/provenance/year_meta/cells/
   metric_summary/行 coverage）等价；
2. DB-only 不读取 artifact 也能服务（artifact 路径缺失/不匹配时仍 200）；DB 未持久化的
   展示性附加字段在 DB-only 时缺省并在 data_source.omitted_fields 明示；
3. 本地 artifact 与 manifest artifact_sha256 相同时补全展示字段，响应与 artifact 模式完全相等
   （除追加的 data_source）；sha 不匹配时绝不使用该 artifact；
4. 只读：DuckDB 连接 read_only=True、DB 文件 sha/内容在请求前后不变；同路径 app.state.duck
   时复用其只读 read_query；
5. 缺库/缺表：db 模式 503（不编造），auto 回退 artifact；坏 manifest/坏行/信任违规：422
   （auto 也不静默回退掩盖）；source=artifact 忽略 DB；非法 source 配置 422；
6. 全部核心用例用 tmp DuckDB（复用 importer 的 DDL/行/manifest 构造器，不写正式库）；
   另有一个 `data_dependent` 真实正式库只读等价用例（不可读时 skip）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.web.api.industry_research import (
    BACKTEST_SUMMARY_ENV,
    INDUSTRY_ARTIFACT_ENV,
    INDUSTRY_DB_ENV,
    INDUSTRY_SOURCE_ENV,
)
from app.web.api.industry_research import (
    router as industry_research_router,
)
from scripts import import_industry_panel_history as panel_import
from scripts import industry_screen as isc
from tests.regression.test_industry_research_api import _panel25, _write_json

#: 可选真实数据用例（不读写正式库，只在可读时比对）；核心用例一律 tmp fixture。
REAL_DB = Path(r"D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb")
REAL_ARTIFACT = (
    Path(__file__).resolve().parents[2]
    / ".planning/2026-12-29-full-completion/industry/industry_history_asof.json"
)

TRUST_FALSE_KEYS = (
    "official_certified",
    "pit_claimed",
    "backtest_eligible",
    "alpha_claimed",
    "investment_advice",
)
QUERIES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("/api/industry-research/query", {"metric": "roic_nopat_median", "year": 2024}),
    ("/api/industry-research/query", {"metric": "roic_nopat_median", "year": 2024, "top": 2}),
    ("/api/industry-research/query", {"metric": "profit_growth_volatility", "year": 2024}),
    (
        "/api/industry-research/query",
        {"metric": "roic_nopat_median", "year": 2023, "ascending": True},
    ),
    ("/api/industry-research/query", {"industry": "制造业", "year": 2024}),
    (
        "/api/industry-research/query",
        {"industry": "C", "metric": "roic_nopat_median"},
    ),
    (
        "/api/industry-research/query",
        {"metric": "roic_nopat_median", "year": 2023, "min": 0.10, "max": 0.50},
    ),
    (
        "/api/industry-research/query",
        {"metric": "industry_stock_positive_return_share_5y", "year": 2024},
    ),
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _api_client() -> TestClient:
    app = FastAPI()
    app.include_router(industry_research_router)
    return TestClient(app)


def _make_panel_db(tmp_path: Path, artifact: dict[str, Any] | None = None) -> tuple[Path, Path, str]:
    """Build a tmp DuckDB with the importer's exact DDL + manifest builder (research-only)."""
    artifact = artifact if artifact is not None else _panel25()
    art_path = _write_json(tmp_path, artifact, "industry_history_asof.json")
    sha = _sha256(art_path)
    imported_at = "2026-12-29T15:00:00+00:00"
    rows = panel_import._extract_expected_rows(artifact, sha)
    assert len(rows[0]) == len(panel_import.HISTORY_COLUMNS) - 1
    imported_db_ts = panel_import._db_timestamp(imported_at)
    db_path = tmp_path / "panel_fixture.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE SCHEMA IF NOT EXISTS backtest")
        con.execute(panel_import.HISTORY_DDL)
        con.execute(panel_import.MANIFEST_DDL)
        placeholders = ", ".join(["?"] * len(panel_import.HISTORY_COLUMNS))
        con.executemany(
            f"INSERT INTO backtest.industry_panel_history VALUES ({placeholders})",
            [(*row, imported_db_ts) for row in rows],
        )
        manifest = panel_import._build_manifest(
            artifact,
            art_path,
            sha,
            rows,
            imported_at=imported_at,
            history=[
                {
                    "artifact_id": artifact["artifact_id"],
                    "artifact_sha256": sha,
                    "generated_at": artifact["generated_at"],
                    "imported_at": imported_at,
                }
            ],
            main_before={"fixture": True},
            legacy_before={"fixture": True},
            table_fp={"rows": len(rows)},
            verification={"fixture": True},
        )
        con.executemany(
            "INSERT INTO backtest.industry_panel_manifest VALUES (?, ?)",
            [(key, value) for key, value in manifest.items()],
        )
    finally:
        con.close()
    return db_path, art_path, sha


def _base_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    source: str,
    db_path: Path,
    artifact_path: Path,
) -> None:
    monkeypatch.setenv(INDUSTRY_SOURCE_ENV, source)
    monkeypatch.setenv(INDUSTRY_DB_ENV, str(db_path))
    monkeypatch.setenv(INDUSTRY_ARTIFACT_ENV, str(artifact_path))
    monkeypatch.setenv(BACKTEST_SUMMARY_ENV, str(tmp_path / "absent_summary.json"))


def _mutate_db(db_path: Path, sql: str, params: list[Any] | None = None) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute(sql, params or [])
    finally:
        con.close()


def _strip_source(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key != "data_source"}


def _assert_overview_core_equal(
    db_payload: dict[str, Any], art_payload: dict[str, Any], *, matched_artifact: bool
) -> None:
    for key in (
        "schema_version",
        "mode",
        "panel_mode",
        "trust_banner",
        "trust",
        "scope",
        "metrics_catalog",
        "not_covered",
        "limitations",
        "coverage",
        "provenance_summary",
    ):
        assert db_payload[key] == art_payload[key], key
    for key in TRUST_FALSE_KEYS:
        assert db_payload["trust"][key] is False, key
    assert db_payload["artifact"]["schema_version"] == art_payload["artifact"]["schema_version"]
    assert db_payload["artifact"]["artifact_id"] == art_payload["artifact"]["artifact_id"]
    assert db_payload["artifact"]["generated_at"] == art_payload["artifact"]["generated_at"]
    if matched_artifact:
        assert db_payload["artifact"] == art_payload["artifact"]
    else:
        # DB-only: path 指向只读 DB 文件；csv 是未持久化的展示字段（缺省）。
        assert db_payload["artifact"]["path"] != art_payload["artifact"]["path"]
        assert db_payload["artifact"].get("csv") is None
    db_years = db_payload["years"]
    art_years = art_payload["years"]
    assert [row["target_year"] for row in db_years] == [
        row["target_year"] for row in art_years
    ]
    for db_row, art_row in zip(db_years, art_years, strict=True):
        # query_overview 的 years 行不含 coverage 子对象；这些计数全部可由 history cells 复算。
        assert db_row == art_row


def _assert_year_core_equal(
    db_payload: dict[str, Any], art_payload: dict[str, Any], *, matched_artifact: bool
) -> None:
    for key in (
        "schema_version",
        "trust_banner",
        "trust",
        "mode",
        "panel_mode",
        "year",
        "target_year",
        "as_of",
        "taxonomy",
        "taxonomy_versions",
        "metric_summary",
    ):
        assert db_payload[key] == art_payload[key], key
    db_year_meta = dict(db_payload["year_meta"])
    art_year_meta = dict(art_payload["year_meta"])
    if matched_artifact:
        assert db_year_meta == art_year_meta
    else:
        # importer 的 YEAR_META_KEYS 不含 panel_notes；DB-only 时为 None（omitted_fields 已明示）。
        assert db_year_meta.pop("panel_notes") is None
        art_year_meta.pop("panel_notes")
        assert db_year_meta == art_year_meta
    assert len(db_payload["industries"]) == len(art_payload["industries"])
    for db_row, art_row in zip(
        db_payload["industries"], art_payload["industries"], strict=True
    ):
        for key in (
            "industry_code",
            "industry_name",
            "taxonomy",
            "taxonomy_version",
            "level",
            "mode",
            "backtest_eligible",
            "n_stocks",
            "n_financial_valid",
            "n_price_valid",
            "formula_version",
            "coverage",
        ):
            assert db_row[key] == art_row[key], (db_row["industry_code"], key)
        assert db_row["metrics"] == art_row["metrics"], db_row["industry_code"]
        if matched_artifact:
            assert db_row == art_row
        else:
            for omitted in ("annual_metric_value_source_counts", "details", "warnings"):
                assert omitted not in db_row
    db_cov = dict(db_payload["coverage"])
    art_cov = dict(art_payload["coverage"])
    if matched_artifact:
        assert db_cov == art_cov
        assert db_payload["label_profile"] == art_payload["label_profile"]
        assert (
            db_payload["non_pit_latest_only_derived_inputs"]
            == art_payload["non_pit_latest_only_derived_inputs"]
        )
    else:
        db_cov.pop("annual_metric_value_source_counts_total")
        art_cov.pop("annual_metric_value_source_counts_total")
        assert db_cov == art_cov
        assert db_payload["coverage"]["annual_metric_value_source_counts_total"] == {}
        assert db_payload["label_profile"] is None
        assert db_payload["non_pit_latest_only_derived_inputs"] is None


def _assert_query_equal(db_payload: dict[str, Any], art_payload: dict[str, Any]) -> None:
    assert db_payload["schema_version"] == art_payload["schema_version"]
    assert db_payload["trust_banner"] == art_payload["trust_banner"]
    assert db_payload["trust"] == art_payload["trust"]
    assert db_payload["artifact"]["schema_version"] == art_payload["artifact"]["schema_version"]
    assert db_payload["artifact"]["artifact_id"] == art_payload["artifact"]["artifact_id"]
    assert db_payload["artifact"]["generated_at"] == art_payload["artifact"]["generated_at"]
    db_core = {k: v for k, v in db_payload.items() if k not in ("artifact", "data_source")}
    art_core = {k: v for k, v in art_payload.items() if k != "artifact"}
    db_history = db_core.get("history")
    art_history = art_core.get("history")
    if isinstance(db_history, list) and isinstance(art_history, list):
        # industry 历史（无 metric）每行含 DB 未持久化的展示附加字段：DB-only 为 None。
        for db_row, art_row in zip(db_history, art_history, strict=True):
            for omitted in ("annual_metric_value_source_counts", "warnings"):
                assert db_row.get(omitted) is None
                db_row.pop(omitted, None)
                art_row.pop(omitted, None)
            assert db_row == art_row
    assert db_core == art_core


# ─── A. DB-only：不读 artifact 也能服务，并与 artifact 核心等价 ─────────────


def test_db_only_serves_without_artifact_and_matches_artifact_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path, art_path, sha = _make_panel_db(tmp_path)
    client = _api_client()
    _base_env(
        monkeypatch, tmp_path, source="artifact", db_path=tmp_path / "absent.duckdb",
        artifact_path=art_path,
    )
    art_overview = client.get("/api/industry-research/overview").json()
    art_year = client.get("/api/industry-research/year/2024").json()
    art_queries = [client.get(url, params=params).json() for url, params in QUERIES]

    # DB 模式 + artifact 路径不存在：只靠正式库表服务（不读 artifact）。
    _base_env(
        monkeypatch, tmp_path, source="db", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 200
    db_overview = resp.json()
    data_source = db_overview["data_source"]
    assert data_source["mode"] == "db"
    assert data_source["core_rebuilt_from_db"] is True
    assert data_source["matched_artifact_used"] is False
    assert data_source["matched_artifact_reason"] == "not_found"
    assert data_source["artifact_sha256"] == sha
    assert data_source["cell_count"] == 7 * 25
    assert data_source["history_table"] == "backtest.industry_panel_history"
    assert data_source["manifest_table"] == "backtest.industry_panel_manifest"
    assert data_source["omitted_fields"]
    assert "year.industries[].details" in data_source["omitted_fields"]
    assert db_overview["artifact"]["path"].endswith("panel_fixture.duckdb")
    _assert_overview_core_equal(db_overview, art_overview, matched_artifact=False)

    resp = client.get("/api/industry-research/year/2024")
    assert resp.status_code == 200
    db_year = resp.json()
    assert db_year["data_source"]["matched_artifact_used"] is False
    _assert_year_core_equal(db_year, art_year, matched_artifact=False)

    for (url, params), art_resp in zip(QUERIES, art_queries, strict=True):
        resp = client.get(url, params=params)
        assert resp.status_code == 200, (params, resp.text)
        db_resp = resp.json()
        assert db_resp["data_source"]["mode"] == "db", params
        _assert_query_equal(db_resp, art_resp)


def test_db_with_matching_artifact_is_full_fidelity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path, art_path, sha = _make_panel_db(tmp_path)
    client = _api_client()
    _base_env(
        monkeypatch, tmp_path, source="artifact", db_path=tmp_path / "absent.duckdb",
        artifact_path=art_path,
    )
    art_overview = client.get("/api/industry-research/overview").json()
    art_year = client.get("/api/industry-research/year/2024").json()
    art_queries = [client.get(url, params=params).json() for url, params in QUERIES]

    _base_env(monkeypatch, tmp_path, source="db", db_path=db_path, artifact_path=art_path)
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 200
    db_overview = resp.json()
    data_source = db_overview["data_source"]
    assert data_source["matched_artifact_used"] is True
    assert data_source["matched_artifact_path"] == str(art_path)
    assert data_source["matched_artifact_reason"] is None
    assert data_source["artifact_sha256"] == sha
    assert data_source["omitted_fields"] == []
    assert _strip_source(db_overview) == art_overview

    resp = client.get("/api/industry-research/year/2024")
    assert resp.status_code == 200
    db_year = resp.json()
    assert db_year["data_source"]["matched_artifact_used"] is True
    assert _strip_source(db_year) == art_year

    for (url, params), art_resp in zip(QUERIES, art_queries, strict=True):
        db_resp = client.get(url, params=params).json()
        assert db_resp["data_source"]["matched_artifact_used"] is True
        assert _strip_source(db_resp) == art_resp


def test_db_sha_mismatch_artifact_is_not_used_for_serving(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path, art_path, sha = _make_panel_db(tmp_path)
    # 另一个合法 artifact（内容不同，sha 不同）：DB 模式必须只服务 DB 自己的快照，不能拿它。
    other = _panel25()
    other_cell = other["years"]["2024"]["industries"][0]["metrics"]["roic_nopat_median"]
    other_cell["value"] = 0.99
    other_path = _write_json(tmp_path, other, "other_artifact.json")
    assert _sha256(other_path) != sha
    client = _api_client()
    _base_env(monkeypatch, tmp_path, source="db", db_path=db_path, artifact_path=other_path)
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 200
    data = resp.json()
    assert data["data_source"]["matched_artifact_used"] is False
    assert data["data_source"]["matched_artifact_reason"] == "sha_mismatch"
    assert data["artifact"]["artifact_id"] == json.loads(
        art_path.read_text(encoding="utf-8")
    )["artifact_id"]
    query = client.get(
        "/api/industry-research/query",
        params={"metric": "roic_nopat_median", "year": 2024},
    ).json()
    # 2024 C 的值仍来自 DB（0.15），不是 other artifact 的 0.99。
    values = {
        row["industry_code"]: row["value"] for row in query["rows"] if row["value"] is not None
    }
    assert values["C"] == 0.15


# ─── B. 只读：read_only=True、文件不变、同路径 store 复用只读 read_query ────


def test_db_is_opened_read_only_and_file_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path, _art_path, _sha = _make_panel_db(tmp_path)
    sha_before = _sha256(db_path)
    mtime_before = db_path.stat().st_mtime_ns
    client = _api_client()
    _base_env(
        monkeypatch, tmp_path, source="db", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    captured: list[dict[str, Any]] = []
    real_connect = duckdb.connect

    def spy(*args: Any, **kwargs: Any) -> Any:
        captured.append(dict(kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(duckdb, "connect", spy)
    for url in (
        "/api/industry-research/overview",
        "/api/industry-research/year/2024",
        "/api/industry-research/query?metric=roic_nopat_median&year=2024&top=2",
    ):
        assert client.get(url).status_code == 200, url
    assert captured, "API should have opened a DuckDB read-only connection"
    assert all(kwargs.get("read_only") is True for kwargs in captured)
    assert _sha256(db_path) == sha_before
    assert db_path.stat().st_mtime_ns == mtime_before
    assert not (db_path.parent / (db_path.name + ".wal")).exists()


def test_db_uses_same_path_app_duck_store_read_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path, _art_path, _sha = _make_panel_db(tmp_path)
    _base_env(
        monkeypatch, tmp_path, source="db", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    monkeypatch.delenv(INDUSTRY_DB_ENV, raising=False)

    class _FakeStore:
        def __init__(self, path: Path) -> None:
            self.db_path = path
            self.calls: list[str] = []
            self._con = duckdb.connect(str(path), read_only=True)

        def read_query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append(sql)
            cursor = self._con.execute(sql, params or [])
            columns = [item[0] for item in cursor.description]
            return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

        def close(self) -> None:
            self._con.close()

    store = _FakeStore(db_path)
    app = FastAPI()
    app.state.duck = store
    app.include_router(industry_research_router)
    client = TestClient(app)
    try:
        resp = client.get("/api/industry-research/overview")
        assert resp.status_code == 200
        data = resp.json()
        assert data["data_source"]["db_path"] == str(db_path)
        assert data["data_source"]["matched_artifact_used"] is False
        assert data["data_source"]["cell_count"] == 7 * 25
    finally:
        store.close()
    assert store.calls, "same-path app.state.duck.read_query should be used (read-only)"
    assert all("INSERT" not in sql.upper() and "UPDATE" not in sql.upper() for sql in store.calls)


# ─── C. 缺库/缺表：db 模式 503；auto 回退 artifact ─────────────────────────


def test_db_missing_returns_503_and_auto_falls_back_to_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fixture_art = _write_json(tmp_path, _panel25(), "industry_history_asof.json")
    empty_db = tmp_path / "empty.duckdb"
    duckdb.connect(str(empty_db)).close()
    missing_db = tmp_path / "missing.duckdb"
    client = _api_client()

    _base_env(
        monkeypatch, tmp_path, source="artifact", db_path=missing_db, artifact_path=fixture_art
    )
    baseline = client.get("/api/industry-research/overview").json()
    assert "data_source" not in baseline

    for db_path, reason, needle in (
        (missing_db, "industry_db_not_found", "未找到"),
        (empty_db, "industry_db_tables_missing", "缺少"),
    ):
        _base_env(monkeypatch, tmp_path, source="db", db_path=db_path, artifact_path=fixture_art)
        for url in (
            "/api/industry-research/overview",
            "/api/industry-research/year/2024",
            "/api/industry-research/query?metric=roic_nopat_median&year=2024",
        ):
            resp = client.get(url)
            assert resp.status_code == 503, (db_path.name, url)
            body = resp.json()
            detail = body["detail"]
            assert detail["reason"] == reason
            assert needle in detail["message"]
            assert "industries" not in body and "rows" not in body

    # auto：DB 缺失/缺表 → 回退原 artifact 行为（响应与 artifact 模式一致，不追加 data_source）。
    for db_path in (missing_db, empty_db):
        _base_env(
            monkeypatch, tmp_path, source="auto", db_path=db_path, artifact_path=fixture_art
        )
        for url in (
            "/api/industry-research/overview",
            "/api/industry-research/year/2024",
            "/api/industry-research/query?metric=roic_nopat_median&year=2024&top=2",
        ):
            resp = client.get(url)
            assert resp.status_code == 200, (db_path.name, url)
            assert "data_source" not in resp.json()


def test_db_partial_tables_is_unavailable_not_fake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    partial = tmp_path / "partial.duckdb"
    con = duckdb.connect(str(partial))
    try:
        con.execute("CREATE SCHEMA IF NOT EXISTS backtest")
        con.execute(panel_import.MANIFEST_DDL)
    finally:
        con.close()
    fixture_art = _write_json(tmp_path, _panel25(), "industry_history_asof.json")
    client = _api_client()
    _base_env(
        monkeypatch, tmp_path, source="db", db_path=partial, artifact_path=fixture_art
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["reason"] == "industry_db_tables_missing"
    assert "industry_panel_history" in detail["error"]


# ─── D. 坏 manifest / 坏行 / 信任违规：422，不编造、不静默回退 ──────────────


@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("manifest_schema", "schema_version"),
        ("manifest_bad_json", "trust_json"),
        ("manifest_missing_key", "coverage_json"),
        ("manifest_cell_count", "cell_count"),
        ("manifest_trust_claim", "alpha_claimed"),
        ("row_missing_cell", "missing"),
        ("row_unknown_metric", "不在 metrics_catalog"),
        ("row_duplicate_cell", "重复 cell"),
        ("row_wrong_unit", "unit"),
        ("row_null_contradiction", "status"),
        ("row_negative_neff", "n_effective"),
        ("row_sha_mismatch", "artifact_sha256"),
        ("row_identity_mismatch", "身份字段不一致"),
    ],
)
def test_db_bad_manifest_or_rows_is_422(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    expected_error: str,
) -> None:
    db_path, _art_path, _sha = _make_panel_db(tmp_path)
    cell_where = "target_year=2024 AND industry_code='C' AND metric='roic_nopat_median'"
    if case == "manifest_schema":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_manifest SET value=? WHERE key='schema_version'",
            ["industry_panel_history_v0"],
        )
    elif case == "manifest_bad_json":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_manifest SET value=? WHERE key='trust_json'",
            ["{not json"],
        )
    elif case == "manifest_missing_key":
        _mutate_db(
            db_path,
            "DELETE FROM backtest.industry_panel_manifest WHERE key='coverage_json'",
        )
    elif case == "manifest_cell_count":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_manifest SET value='999' WHERE key='cell_count'",
        )
    elif case == "manifest_trust_claim":
        bad_trust = {
            "level": "research_approximate",
            "banner": isc.TRUST_BANNER,
            "official_certified": False,
            "pit_claimed": False,
            "backtest_eligible": False,
            "alpha_claimed": True,
            "investment_advice": False,
        }
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_manifest SET value=? WHERE key='trust_json'",
            [json.dumps(bad_trust, ensure_ascii=False)],
        )
    elif case == "row_missing_cell":
        _mutate_db(
            db_path, f"DELETE FROM backtest.industry_panel_history WHERE {cell_where}"
        )
        # 同步 manifest 计数，才能命中「某行业 cells 缺指标」分支（否则先报 cell_count）。
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_manifest SET value='174' WHERE key='cell_count'",
        )
    elif case == "row_unknown_metric":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_history SET metric='bogus_metric' "
            f"WHERE {cell_where}",
        )
    elif case == "row_duplicate_cell":
        _mutate_db(
            db_path,
            "INSERT INTO backtest.industry_panel_history "
            "SELECT * FROM backtest.industry_panel_history "
            f"WHERE {cell_where} LIMIT 1",
        )
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_manifest SET value='176' WHERE key='cell_count'",
        )
    elif case == "row_wrong_unit":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_history SET unit='bogus_unit' "
            f"WHERE {cell_where}",
        )
    elif case == "row_null_contradiction":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_history SET value=NULL, null_reason=NULL, "
            f"status='ok' WHERE {cell_where}",
        )
    elif case == "row_negative_neff":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_history SET n_effective=-1 "
            f"WHERE {cell_where}",
        )
    elif case == "row_sha_mismatch":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_history SET artifact_sha256='deadbeef' "
            f"WHERE {cell_where}",
        )
    elif case == "row_identity_mismatch":
        _mutate_db(
            db_path,
            "UPDATE backtest.industry_panel_history SET n_stocks=n_stocks+1 "
            f"WHERE {cell_where}",
        )

    client = _api_client()
    _base_env(
        monkeypatch, tmp_path, source="db", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 422, case
    body = resp.json()
    detail = body["detail"]
    assert detail["reason"] == "industry_db_invalid", case
    assert "校验失败" in detail["message"]
    assert expected_error in detail["error"], (case, detail["error"])
    assert "industries" not in body and "rows" not in body

    # auto 模式也不静默回退掩盖坏 DB（即便本地 artifact 合法存在）。
    _base_env(
        monkeypatch, tmp_path, source="auto", db_path=db_path,
        artifact_path=_write_json(tmp_path, _panel25(), "matching_artifact.json"),
    )
    resp_auto = client.get("/api/industry-research/overview")
    assert resp_auto.status_code == 422, case
    assert resp_auto.json()["detail"]["reason"] == "industry_db_invalid"
    assert "industries" not in resp_auto.json()


def test_db_manifest_missing_key_value_columns_is_422_and_auto_does_not_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M1 回归：manifest 表缺 key/value 契约列 → 422（db 与 auto 均 422；auto 不静默回退）。"""
    db_path, art_path, _sha = _make_panel_db(tmp_path)
    # 把 manifest 表换成缺 key/value 契约列的结构（外部破坏/非 importer 契约）。
    _mutate_db(db_path, "DROP TABLE backtest.industry_panel_manifest")
    _mutate_db(
        db_path, "CREATE TABLE backtest.industry_panel_manifest (wrong_col VARCHAR)"
    )
    _mutate_db(db_path, "INSERT INTO backtest.industry_panel_manifest VALUES ('dirty')")
    client = _api_client()

    _base_env(
        monkeypatch, tmp_path, source="db", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 422, resp.text
    body = resp.json()
    detail = body["detail"]
    assert detail["reason"] == "industry_db_invalid"
    assert "校验失败" in detail["message"]
    assert "manifest" in detail["error"] and "key" in detail["error"]
    assert "value" in detail["error"]
    assert "industries" not in body and "rows" not in body

    # auto + 合法 artifact 存在：坏 manifest 表结构仍 422，不得静默回退成 artifact 200。
    _base_env(monkeypatch, tmp_path, source="auto", db_path=db_path, artifact_path=art_path)
    resp_auto = client.get("/api/industry-research/overview")
    assert resp_auto.status_code == 422, resp_auto.text
    auto_body = resp_auto.json()
    assert auto_body["detail"]["reason"] == "industry_db_invalid"
    assert "data_source" not in auto_body
    assert "industries" not in auto_body and "rows" not in auto_body


def test_db_year_meta_non_numeric_key_is_422_not_500(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M1 回归：year_meta_json 非法年份键（非数字）→ 422 而非未捕获 ValueError/500。"""
    db_path, art_path, _sha = _make_panel_db(tmp_path)
    con = duckdb.connect(str(db_path))
    try:
        raw = con.execute(
            "SELECT value FROM backtest.industry_panel_manifest WHERE key='year_meta_json'"
        ).fetchone()[0]
        parsed = json.loads(raw)
        parsed["not_a_year"] = parsed["2024"]
        con.execute(
            "UPDATE backtest.industry_panel_manifest SET value=? WHERE key='year_meta_json'",
            [json.dumps(parsed, ensure_ascii=False)],
        )
        # year_count 同步为 3：保证前面「年份数一致」检查通过，命中非法年份键分支。
        con.execute(
            "UPDATE backtest.industry_panel_manifest SET value=? WHERE key='year_count'",
            [str(len(parsed))],
        )
    finally:
        con.close()
    client = _api_client()

    _base_env(
        monkeypatch, tmp_path, source="db", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 422, resp.text
    body = resp.json()
    detail = body["detail"]
    assert detail["reason"] == "industry_db_invalid"
    assert "年份键" in detail["error"] and "非整数" in detail["error"]
    assert "industries" not in body and "rows" not in body

    _base_env(monkeypatch, tmp_path, source="auto", db_path=db_path, artifact_path=art_path)
    resp_auto = client.get("/api/industry-research/overview")
    assert resp_auto.status_code == 422, resp_auto.text
    auto_body = resp_auto.json()
    assert auto_body["detail"]["reason"] == "industry_db_invalid"
    assert "data_source" not in auto_body
    assert "industries" not in auto_body and "rows" not in auto_body


# ─── E. source 选择：artifact 忽略 DB；auto 优先 DB；非法配置 422 ───────────


def test_source_mode_selection_and_invalid_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path, art_path, _sha = _make_panel_db(tmp_path)
    client = _api_client()
    _base_env(monkeypatch, tmp_path, source="artifact", db_path=db_path, artifact_path=art_path)
    art_resp = client.get("/api/industry-research/overview").json()
    assert "data_source" not in art_resp

    # auto：有可用 DB 就优先 DB（即使 artifact 文件缺失）。
    _base_env(
        monkeypatch, tmp_path, source="auto", db_path=db_path,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 200
    data = resp.json()
    assert data["data_source"]["mode"] == "db"
    assert data["data_source"]["matched_artifact_used"] is False
    _assert_overview_core_equal(data, art_resp, matched_artifact=False)

    # 非法 source 配置 → 422（不默认吞掉）。
    monkeypatch.setenv(INDUSTRY_SOURCE_ENV, "bogus")
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["reason"] == "industry_source_mode_invalid"
    assert "数据源配置非法" in detail["message"]


# ─── F. 可选真实正式库只读等价（不可读即 skip；不写正式库）──────────────────


@pytest.mark.data_dependent
def test_real_formal_db_db_only_matches_artifact_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if not REAL_DB.is_file() or not REAL_ARTIFACT.is_file():
        pytest.skip("formal DB or planning artifact not present in this checkout")
    try:
        probe = duckdb.connect(str(REAL_DB), read_only=True)
        probe.close()
    except Exception as exc:  # locked by another writer; not our failure
        pytest.skip(f"formal DB not readable right now: {type(exc).__name__}: {exc}")

    client = _api_client()
    _base_env(
        monkeypatch, tmp_path, source="artifact", db_path=tmp_path / "absent.duckdb",
        artifact_path=REAL_ARTIFACT,
    )
    art_overview = client.get("/api/industry-research/overview").json()
    art_year = client.get("/api/industry-research/year/2024").json()
    art_queries = [client.get(url, params=params).json() for url, params in QUERIES]

    _base_env(
        monkeypatch, tmp_path, source="db", db_path=REAL_DB,
        artifact_path=tmp_path / "missing_artifact.json",
    )
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 200, resp.text
    db_overview = resp.json()
    data_source = db_overview["data_source"]
    assert data_source["cell_count"] == 3325
    assert data_source["matched_artifact_used"] is False
    assert data_source["matched_artifact_reason"] == "not_found"
    _assert_overview_core_equal(db_overview, art_overview, matched_artifact=False)

    resp = client.get("/api/industry-research/year/2024")
    assert resp.status_code == 200
    db_year = resp.json()
    _assert_year_core_equal(db_year, art_year, matched_artifact=False)

    for (url, params), art_resp in zip(QUERIES, art_queries, strict=True):
        resp = client.get(url, params=params)
        assert resp.status_code == 200, (params, resp.text)
        _assert_query_equal(resp.json(), art_resp)
