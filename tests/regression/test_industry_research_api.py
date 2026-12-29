"""行业研究只读 API 回归（2026-12-29；Web 接入 W8）

守住五件事：
1. overview/year/query(metric/top/industry/阈值) 与 `scripts.industry_screen` CLI `--json`
   同结构、同语义（排序方向含 lower_better / null 排最后 / top 默认最新年 / 阈值排除 null）；
2. 信任边界字段原样传递：trust_banner/trust 的五个 false 一个不少；
3. artifact 缺失 → 503 + 可读中文 message；坏 JSON/schema/信任违规 → 422，不返回伪造数据；
4. backtest-summary 缺失 → 200 `available=false`；tmp fixture → 原样透传 + 固定 trust；
5. 全程 tmp fixture + 环境变量覆盖，不碰正式库、不依赖 planning 真 artifact。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.web.api.industry_research import (
    BACKTEST_SUMMARY_ENV,
    INDUSTRY_ARTIFACT_ENV,
    INDUSTRY_SOURCE_ENV,
)
from app.web.api.industry_research import (
    router as industry_research_router,
)
from scripts import industry_screen as isc
from tests.regression.test_industry_screen import _asof_artifact

TRUST_FALSE_KEYS = (
    "official_certified",
    "pit_claimed",
    "backtest_eligible",
    "alpha_claimed",
    "investment_advice",
)
NEW_METRICS: tuple[str, ...] = tuple(
    name for name in isc.METRIC_CATALOG if name not in isc.LEGACY_METRIC_NAMES
)
VALUE_METRIC = "industry_stock_positive_return_share_5y"
LONG_RUN_METRIC = "industry_stock_long_run_return_median_5y"


def _panel25() -> dict[str, Any]:
    """把 16 指标 A fixture 扩成新默认 25 指标形状（仅构造测试数据；口径由引擎计算）。"""
    assert len(NEW_METRICS) == 9
    art = copy.deepcopy(_asof_artifact())
    catalog = {name: copy.deepcopy(meta) for name, meta in isc.METRIC_CATALOG.items()}
    art["metrics_catalog"] = catalog
    art["scope"]["metric_count"] = len(catalog)
    share = {"C": 0.70, "I": 0.45, "K": 0.20, "O": 0.10}
    long_run = {"C": 0.20, "I": 0.05, "K": None, "O": None}
    for year_key, yobj in art["years"].items():
        bump = 0.05 if year_key == "2024" else 0.0
        shift = 0.02 if year_key == "2024" else 0.0
        for row in yobj["industries"]:
            code = row["industry_code"]
            n = int(row["n_stocks"])
            # 与真实 artifact 同口径：行 coverage 是成员计数的精确除法（非 4 位舍入）。
            # DB 重建按同一公式还原，等价测试才能逐值相等（真实 133 行已验证）。
            n_fin = int(row.get("n_financial_valid") or 0)
            n_price = int(row.get("n_price_valid") or 0)
            row["coverage"] = {
                "annual_report": n_fin / n if n else None,
                "annual_period_eligible": n_fin / n if n else None,
                "price_and_shares": n_price / n if n else None,
            }
            for name in NEW_METRICS:
                if name == VALUE_METRIC:
                    value: float | None = round(share[code] + bump, 4)
                    reason: str | None = None
                elif name == LONG_RUN_METRIC and long_run[code] is not None:
                    value = round(float(long_run[code]) + shift, 4)
                    reason = None
                else:
                    value = None
                    reason = (
                        "history_before_loaded_window"
                        if name == LONG_RUN_METRIC
                        else "not_computed_in_fixture"
                    )
                row["metrics"][name] = {
                    "metric": name,
                    "value": value,
                    "unit": catalog[name]["unit"],
                    "n_effective": n if value is not None else 0,
                    "n_total": n,
                    "null_reason": reason,
                    "status": "ok" if value is not None else "uncomputable",
                    "formula_version": "industry_panel_v1",
                }
    return art


def _write_json(tmp_path: Path, payload: Any, name: str) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _api_client() -> TestClient:
    app = FastAPI()
    app.include_router(industry_research_router)
    return TestClient(app)


@pytest.fixture()
def artifact_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = _write_json(tmp_path, _panel25(), "industry_history_asof.json")
    monkeypatch.setenv(INDUSTRY_ARTIFACT_ENV, str(path))
    # 本文件只验证 artifact 模式（CLI 同结构）；DB 优先/回退单独在 test_industry_research_db_api.py。
    monkeypatch.setenv(INDUSTRY_SOURCE_ENV, "artifact")
    # 默认把摘要路径指到不存在的 tmp 文件：测试不依赖仓库里的真实摘要产物。
    monkeypatch.setenv(BACKTEST_SUMMARY_ENV, str(tmp_path / "absent_summary.json"))
    return path


@pytest.fixture()
def api_client(artifact_path: Path) -> TestClient:
    return _api_client()


def _cli_json(
    capsys: pytest.CaptureFixture[str], artifact_path: Path, *args: str
) -> dict[str, Any]:
    """跑真实 CLI `--json`，返回解析后的 JSON（同结构验收基准）。"""
    code = isc.main(["--artifact", str(artifact_path), "--json", *args])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    return json.loads(captured.out)


def _summary_payload() -> dict[str, Any]:
    return {
        "schema": "backtest_results_summary_v1",
        "updated_at": "2026-12-29T20:00:00+08:00",
        "notes": "回测为研究性历史模拟；PARTIAL 表示存在未认证 PIT/口径边界；不构成 alpha。",
        "runs": [
            {
                "key": "longhold_5y",
                "label": "5年持有近似",
                "verdict": "PARTIAL",
                "reason_codes": ["no_walk_forward_split", "delist_unprovable_gap"],
                "counts": {"A": 3, "B": 12, "U": 4, "E": 1},
                "highlights": [{"label": "lift中位", "value": "1.20"}],
                "note": "含成本/滑点近似；缺失不当可信。",
            },
            {
                "key": "longhold_10y",
                "label": "10年持有近似",
                "verdict": "FAIL",
                "reason_codes": ["no_walk_forward_split"],
                "counts": {"A": 0, "B": 5, "U": 6, "E": 2},
                "highlights": [{"label": "lift中位", "value": "0.95"}],
                "note": "样本少。",
            },
        ],
    }


# ─── A. overview / year：同 CLI 结构 + 信任边界原样 ───────────────────────


def test_overview_matches_cli_json_and_keeps_trust_boundary(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get("/api/industry-research/overview")
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(capsys, artifact_path)
    assert data["schema_version"] == isc.QUERY_SCHEMA_VERSION
    assert data["mode"] == "overview"
    assert data["panel_mode"] == "A"
    assert data["trust_banner"] == isc.TRUST_BANNER
    for key in TRUST_FALSE_KEYS:
        assert data["trust"][key] is False, key
    assert data["trust"]["level"] == "research_approximate"
    assert len(data["metrics_catalog"]) == 25
    assert len(NEW_METRICS) == 9
    assert [row["target_year"] for row in data["years"]] == [2023, 2024]
    assert all(row["mode"] == "A" for row in data["years"])
    assert data["scope"]["mode"] == "A"
    assert data["scope"]["metric_count"] == 25
    assert [item["metric"] for item in data["not_covered"]] == ["whole_industry_market_share"]
    assert data["limitations"]
    assert data["artifact"]["artifact_id"].endswith("A_asof_uncertified_approx")


def test_year_endpoint_matches_cli_and_rejects_unknown_year(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get("/api/industry-research/year/2024")
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(capsys, artifact_path, "--year", "2024")
    assert data["mode"] == "year"
    assert data["year"] == 2024 and data["target_year"] == 2024
    assert data["as_of"] == "2025-05-06"
    assert data["taxonomy"] == "capco_association"
    assert [row["industry_code"] for row in data["industries"]] == ["C", "I", "K", "O"]
    assert len(data["industries"][0]["metrics"]) == 25
    assert len(data["metrics_catalog"]) == 25
    assert data["year_meta"]["mode"] == "A"
    assert data["year_meta"]["backtest_eligible"] is False
    assert data["coverage"]

    unknown = api_client.get("/api/industry-research/year/2018")
    assert unknown.status_code == 422
    detail = unknown.json()["detail"]
    assert detail["reason"] == "invalid_query"
    assert "2018" in detail["message"] and "不在 artifact 中" in detail["message"]

    not_a_year = api_client.get("/api/industry-research/year/not-a-year")
    assert not_a_year.status_code == 422


# ─── B. query：metric / top / industry / 阈值 / 排序方向 与 CLI 同语义 ────


def test_query_metric_and_direction_follow_cli(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get(
        "/api/industry-research/query",
        params={"metric": "roic_nopat_median", "year": 2023},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(
        capsys, artifact_path, "--metric", "roic_nopat_median", "--year", "2023"
    )
    assert data["mode"] == "metric"
    assert data["order"] == "value_desc"
    assert [row["industry_code"] for row in data["rows"]] == ["C", "I", "K"]
    assert [row["value"] for row in data["rows"]] == [0.12, 0.06, None]
    assert data["rows"][-1]["null_reason"] == "no_effective_roic_nopat"
    assert data["rows"][-1]["status"] != "ok"
    assert data["n_with_value"] == 2 and data["n_null"] == 1
    assert data["direction"] == "higher_better"
    for key in TRUST_FALSE_KEYS:
        assert data["trust"][key] is False, key

    # lower_better 指标：默认低→高，null 仍排最后（方向逻辑来自 CLI 单一实现）。
    resp = api_client.get(
        "/api/industry-research/query",
        params={"metric": "profit_growth_volatility", "year": 2024},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(
        capsys, artifact_path, "--metric", "profit_growth_volatility", "--year", "2024"
    )
    assert data["order"] == "value_asc"
    assert [row["industry_code"] for row in data["rows"]] == ["C", "O", "I", "K"]
    assert [row["value"] for row in data["rows"]] == [0.18, 0.5, 0.7, None]

    # --ascending：反向取 bottom。
    resp = api_client.get(
        "/api/industry-research/query",
        params={"metric": "roic_nopat_median", "year": 2023, "ascending": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(
        capsys, artifact_path, "--metric", "roic_nopat_median", "--year", "2023", "--ascending"
    )
    assert data["order"] == "value_asc"
    assert [row["industry_code"] for row in data["rows"]] == ["I", "C", "K"]

    # 新 25 指标目录中的新指标同样可查。
    resp = api_client.get(
        "/api/industry-research/query",
        params={"metric": VALUE_METRIC, "year": 2024},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(capsys, artifact_path, "--metric", VALUE_METRIC, "--year", "2024")
    assert [row["industry_code"] for row in data["rows"]] == ["C", "I", "K", "O"]
    assert [row["value"] for row in data["rows"]] == [0.75, 0.5, 0.25, 0.15]


def test_query_top_matches_cli(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get(
        "/api/industry-research/query",
        params={"metric": "roic_nopat_median", "year": 2024, "top": 2},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(
        capsys, artifact_path, "--metric", "roic_nopat_median", "--year", "2024", "--top", "2"
    )
    assert data["mode"] == "top"
    assert data["requested_top"] == 2 and data["n_returned"] == 2
    assert data["year"] == 2024 and data["year_selection"] == "specified_year"
    assert [row["rank"] for row in data["rows"]] == [1, 2]
    assert [row["industry_code"] for row in data["rows"]] == ["C", "I"]
    assert [row["value"] for row in data["rows"]] == [0.15, 0.08]

    # 不给 year 时与 CLI 一样默认最新目标年。
    resp = api_client.get(
        "/api/industry-research/query",
        params={"metric": "roic_nopat_median", "top": 1},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(capsys, artifact_path, "--metric", "roic_nopat_median", "--top", "1")
    assert data["year_selection"] == "latest_year_default"
    assert data["year"] == 2024
    assert [row["rank"] for row in data["rows"]] == [1]
    assert [row["industry_code"] for row in data["rows"]] == ["C"]


def test_query_thresholds_match_cli(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get(
        "/api/industry-research/query",
        params={
            "metric": "roic_nopat_median",
            "year": 2023,
            "min": 0.10,
            "max": 0.50,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(
        capsys,
        artifact_path,
        "--metric",
        "roic_nopat_median",
        "--year",
        "2023",
        "--min",
        "0.10",
        "--max",
        "0.50",
    )
    assert data["threshold_applied"] is True
    assert [row["industry_code"] for row in data["rows"]] == ["C"]
    assert data["n_null_excluded_by_threshold"] == 1
    assert data["nulls_included_in_rows"] is False


def test_query_industry_by_name_and_code_matches_cli(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get(
        "/api/industry-research/query",
        params={"industry": "制造业", "year": 2024},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(capsys, artifact_path, "--industry", "制造业", "--year", "2024")
    assert data["mode"] == "industry"
    assert data["industry_code"] == "C"
    assert data["industry_names"] == ["制造业"]
    assert data["metric"] is None
    assert [row["year"] for row in data["history"]] == [2024]
    assert len(data["history"][0]["metrics"]) == 25

    # 指标 + 行业 → 单行业跨年指标历史。
    resp = api_client.get(
        "/api/industry-research/query",
        params={"industry": "C", "metric": "roic_nopat_median"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(
        capsys, artifact_path, "--industry", "C", "--metric", "roic_nopat_median"
    )
    assert data["mode"] == "industry"
    assert data["metric"] == "roic_nopat_median"
    assert [row["year"] for row in data["rows"]] == [2023, 2024]
    assert [row["value"] for row in data["rows"]] == [0.12, 0.15]
    assert data["industry_names"] == ["制造业"]

    # 名称唯一子串（同 CLI 的模糊匹配）。
    resp = api_client.get(
        "/api/industry-research/query",
        params={"industry": "房地产", "year": 2024},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data == _cli_json(capsys, artifact_path, "--industry", "房地产", "--year", "2024")
    assert data["industry_code"] == "K"


def test_query_without_params_matches_cli_overview(
    api_client: TestClient, artifact_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = api_client.get("/api/industry-research/query")
    assert resp.status_code == 200
    assert resp.json() == _cli_json(capsys, artifact_path)
    assert resp.json()["mode"] == "overview"


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"min": 0.1}, "--min/--max"),
        ({"metric": "roic_nopat_median", "min": 0.5, "max": 0.1}, "区间为空"),
        ({"top": 3}, "--top"),
        ({"metric": "roic_nopat_median", "top": 3, "industry": "C"}, "不能与 --industry"),
        ({"ascending": True}, "--ascending"),
        ({"metric": "not_a_metric"}, "未知指标"),
        ({"year": 2018}, "不在 artifact 中"),
        ({"metric": "roic_nopat_median", "top": 0}, "--top 必须是正整数"),
        ({"metric": "roic_nopat_median", "year": 2024, "as_of": "2024-05-06"}, "不一致"),
        ({"industry": "不存在的行业"}, "未知行业"),
    ],
)
def test_invalid_query_is_422_with_cli_message(
    api_client: TestClient, params: dict[str, Any], expected: str
) -> None:
    resp = api_client.get("/api/industry-research/query", params=params)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["reason"] == "invalid_query"
    assert expected in detail["message"]


def test_non_finite_threshold_is_rejected(api_client: TestClient) -> None:
    for value in ("nan", "inf"):
        resp = api_client.get(
            "/api/industry-research/query",
            params={"metric": "roic_nopat_median", "min": value},
        )
        assert resp.status_code == 422, value


# ─── C. 信任边界：所有查询端点 trust false 齐全 ────────────────────────────


def test_all_query_endpoints_carry_trust_false_flags(api_client: TestClient) -> None:
    endpoints = [
        "/api/industry-research/overview",
        "/api/industry-research/year/2024",
        "/api/industry-research/query?metric=roic_nopat_median&year=2024",
        "/api/industry-research/query?metric=roic_nopat_median&year=2024&top=2",
        "/api/industry-research/query?industry=C&year=2024",
        "/api/industry-research/query",
    ]
    for url in endpoints:
        resp = api_client.get(url)
        assert resp.status_code == 200, url
        data = resp.json()
        assert data["trust_banner"] == isc.TRUST_BANNER, url
        for key in TRUST_FALSE_KEYS:
            assert data["trust"][key] is False, (url, key)
        assert data["artifact"]["schema_version"] == isc.SCHEMA_VERSION, url


# ─── D. artifact 缺失/损坏/信任违规：绝不返回伪造数据 ──────────────────────


def test_missing_artifact_returns_503_without_fake_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(INDUSTRY_ARTIFACT_ENV, str(tmp_path / "missing.json"))
    monkeypatch.setenv(INDUSTRY_SOURCE_ENV, "artifact")
    client = _api_client()
    urls = (
        "/api/industry-research/overview",
        "/api/industry-research/year/2024",
        "/api/industry-research/query?metric=roic_nopat_median&year=2024",
    )
    for url in urls:
        resp = client.get(url)
        assert resp.status_code == 503, url
        body = resp.json()
        detail = body["detail"]
        assert detail["reason"] == "industry_artifact_not_built"
        assert "尚未构建" in detail["message"]
        assert "--build" in detail["message"]
        assert "industries" not in body and "rows" not in body


@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("corrupt_json", None),
        ("schema_version", "schema_version"),
        ("alpha_claimed", "alpha_claimed"),
        ("pit_certified", "pit_certified"),
        ("banner", "诚实边界关键词"),
        ("mode_mismatch", "不一致"),
    ],
)
def test_bad_or_untrusted_artifact_is_422(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    expected_error: str | None,
) -> None:
    art = _panel25()
    text = ""
    if case == "corrupt_json":
        text = "{not valid json"
    elif case == "schema_version":
        art["schema_version"] = "industry_history_v0"
        text = json.dumps(art, ensure_ascii=False)
    elif case == "alpha_claimed":
        art["trust"]["alpha_claimed"] = True
        text = json.dumps(art, ensure_ascii=False)
    elif case == "pit_certified":
        art["pit_certified"] = True
        text = json.dumps(art, ensure_ascii=False)
    elif case == "banner":
        art["trust"]["banner"] = "官方认证 PIT 可回测 alpha"
        text = json.dumps(art, ensure_ascii=False)
    elif case == "mode_mismatch":
        art["years"]["2024"]["mode"] = "L"
        text = json.dumps(art, ensure_ascii=False)
    path = tmp_path / f"bad_{case}.json"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv(INDUSTRY_ARTIFACT_ENV, str(path))
    monkeypatch.setenv(INDUSTRY_SOURCE_ENV, "artifact")
    client = _api_client()
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 422
    body = resp.json()
    detail = body["detail"]
    assert detail["reason"] == "industry_artifact_invalid"
    assert "校验失败" in detail["message"]
    assert detail["error"]
    if expected_error is not None:
        assert expected_error in detail["error"]
    assert "industries" not in body and "rows" not in body


def test_deleted_artifact_is_not_served_from_stale_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = _write_json(tmp_path, _panel25(), "ephemeral.json")
    monkeypatch.setenv(INDUSTRY_ARTIFACT_ENV, str(path))
    monkeypatch.setenv(INDUSTRY_SOURCE_ENV, "artifact")
    client = _api_client()
    assert client.get("/api/industry-research/overview").status_code == 200
    path.unlink()
    resp = client.get("/api/industry-research/overview")
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "industry_artifact_not_built"


# ─── E. backtest-summary：缺失 available=false；fixture 透传 + trust ───────


def test_backtest_summary_missing_returns_available_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(BACKTEST_SUMMARY_ENV, str(tmp_path / "absent_summary.json"))
    client = _api_client()
    resp = client.get("/api/industry-research/backtest-summary")
    assert resp.status_code == 200
    data = resp.json()
    assert data["available"] is False
    assert data["message"] == "回测结果摘要尚未生成"
    assert "runs" not in data
    trust = data["trust"]
    assert trust["level"] == "research_approximate"
    for key in ("official_certified", "pit_claimed", "alpha_claimed", "investment_advice"):
        assert trust[key] is False, key
    assert "研究用近似" in trust["banner"]
    assert "不构成 alpha" in trust["banner"]


def test_backtest_summary_available_without_industry_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(INDUSTRY_ARTIFACT_ENV, str(tmp_path / "missing_artifact.json"))
    path = _write_json(tmp_path, _summary_payload(), "results_summary.json")
    monkeypatch.setenv(BACKTEST_SUMMARY_ENV, str(path))
    client = _api_client()
    resp = client.get("/api/industry-research/backtest-summary")
    assert resp.status_code == 200
    assert resp.json()["available"] is True


def test_backtest_summary_fixture_passthrough_with_trust(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _summary_payload()
    path = _write_json(tmp_path, payload, "results_summary.json")
    monkeypatch.setenv(BACKTEST_SUMMARY_ENV, str(path))
    client = _api_client()
    resp = client.get("/api/industry-research/backtest-summary")
    assert resp.status_code == 200
    data = resp.json()
    assert data["available"] is True
    for key, value in payload.items():
        assert data[key] == value, key
    assert data["runs"] == payload["runs"]
    assert data["runs"][0]["counts"] == {"A": 3, "B": 12, "U": 4, "E": 1}
    assert data["runs"][0]["highlights"] == [{"label": "lift中位", "value": "1.20"}]
    assert data["runs"][0]["reason_codes"] == ["no_walk_forward_split", "delist_unprovable_gap"]
    trust = data["trust"]
    assert trust["level"] == "research_approximate"
    for key in ("official_certified", "pit_claimed", "alpha_claimed", "investment_advice"):
        assert trust[key] is False, key
    assert "研究用近似" in trust["banner"]
    assert "不构成 alpha" in trust["banner"] and "非投资建议" in trust["banner"]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("{not json", "backtest_summary_unreadable"),
        ('["not", "an", "object"]', "backtest_summary_invalid"),
        ('{"schema": "backtest_results_summary_v0"}', "backtest_summary_schema_unsupported"),
    ],
)
def test_bad_backtest_summary_is_422(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str, reason: str
) -> None:
    path = tmp_path / "results_summary.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv(BACKTEST_SUMMARY_ENV, str(path))
    client = _api_client()
    resp = client.get("/api/industry-research/backtest-summary")
    assert resp.status_code == 422
    body = resp.json()
    detail = body["detail"]
    assert detail["reason"] == reason
    assert detail["message"]
    assert "runs" not in body
