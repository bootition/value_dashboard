"""Runnable CLI/runner entry for the research backtest engine (task-61).

Fast tests only: synthetic fixture for runner logic, CliRunner for command wiring.
The real 927-code CLI run is recorded separately in .planning evidence.
"""
from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

import app.core.backtest.runner as runner_mod
from app.core.backtest import demo_definition
from app.core.backtest.runner import (
    default_price_window,
    load_stock_codes,
    run_definition_from_staging,
    run_definition_on_data,
)
from tests.regression.test_backtest_portfolio import build_demo_market


def test_runner_on_data_writes_complete_run(tmp_path: Path):
    out = tmp_path / "run.json"
    result = run_definition_on_data(
        demo_definition("portfolio"), build_demo_market(), out_path=out
    )
    assert result["verdict"] == "CERTIFIED", result["reason_codes"]
    assert result["payload"]["long_term_claim_eligible"] is True
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["verdict"] == "CERTIFIED"
    assert saved["result_hash"] == result["result_hash"]
    assert "definition" in saved and "payload" in saved and "audit" in saved


def test_runner_from_staging_overrides_and_manifest(tmp_path: Path, monkeypatch):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "financial.parquet").write_bytes(b"placeholder")
    codes_file = tmp_path / "codes.json"
    codes_file.write_text(json.dumps(["600519", "000001"]), encoding="utf-8")
    definition_file = tmp_path / "definition.json"
    definition_file.write_text(
        json.dumps(demo_definition("portfolio"), ensure_ascii=False), encoding="utf-8"
    )
    out = tmp_path / "cli-run.json"
    captured: dict = {}
    base = build_demo_market()

    class Wrapped:
        staging_warnings = ["subset_loaded:codes=2"]

        def __getattr__(self, name):
            return getattr(base, name)

        def staging_manifest(self):
            return {"kind": "staging_parquet", "test_wrapper": True}

    def fake_loader(root, **kwargs):
        captured.update(root=root, **kwargs)
        return Wrapped()

    monkeypatch.setattr(runner_mod, "from_backtest_staging", fake_loader)
    envelope = run_definition_from_staging(
        definition_file,
        staging,
        stock_codes_path=codes_file,
        date_from="2019-01-01",
        date_to="2024-12-31",
        benchmark_id="DEMO300",
        out_path=out,
    )
    assert envelope["result"]["verdict"] == "CERTIFIED"
    assert envelope["staging_warnings"] == ["subset_loaded:codes=2"]
    assert captured["root"] == staging.resolve()
    assert captured["stock_codes"] == ["000001", "600519"]
    assert captured["benchmark_id"] == "DEMO300"
    assert captured["financial_path"] == staging.resolve() / "financial.parquet"
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["verdict"] == "CERTIFIED"
    assert saved["definition"]["benchmark_id"] == "DEMO300"
    assert saved["definition"]["formation"]["dates"] == ["2019-05-01", "2020-05-01", "2022-05-02"]
    assert envelope["price_window"]["inferred"] is False

    # price_from/price_to only change the loaded price/status window; they must
    # not rewrite formation dates (unlike date_from/date_to).
    captured.clear()
    out2 = tmp_path / "price-window-run.json"
    envelope2 = run_definition_from_staging(
        definition_file,
        staging,
        stock_codes_path=codes_file,
        price_from="2015-01-01",
        price_to="2025-12-31",
        out_path=out2,
    )
    assert captured["date_from"] == "2015-01-01"
    assert captured["date_to"] == "2025-12-31"
    saved2 = json.loads(out2.read_text(encoding="utf-8"))
    assert saved2["definition"]["formation"]["dates"] == ["2019-05-01", "2020-05-01", "2022-05-02"]
    assert envelope2["price_window"]["price_override_only"] is True


def test_load_stock_codes_shapes(tmp_path: Path):
    p1 = tmp_path / "a.json"
    p1.write_text(json.dumps(["600519", "000001", "600519"]), encoding="utf-8")
    assert load_stock_codes(p1) == ["000001", "600519"]
    p2 = tmp_path / "b.json"
    p2.write_text(json.dumps({"stock_codes": ["600519"]}), encoding="utf-8")
    assert load_stock_codes(p2) == ["600519"]


def test_default_price_window_avoids_pre_history_status_pollution():
    # 2016–2024 A/B must not load 1990–2014 rows whose ST/halt status is unknown;
    # otherwise per-stock full-window status_known fails and every A/B becomes U.
    start, end = default_price_window({
        "mode": "research_ab",
        "formation": {"frequency": "annual", "start": "2016-01-01", "end": "2024-12-31", "holding_days": 250},
    })
    assert start == "2015-01-01"
    assert end is not None and end >= "2025-12-31"
    assert default_price_window({
        "mode": "research_ab", "formation": {"dates": ["2019-05-01", "2022-05-02"], "holding_days": 40},
    }) == ("2018-01-01", "2023-05-07")


def test_cli_help_exposes_research_entry_without_truthfulness_claims():
    from app.cli.main import app

    runner = CliRunner()
    root_help = runner.invoke(app, ["backtest", "--help"])
    assert root_help.exit_code == 0, root_help.output
    assert "run" in root_help.output
    assert "PARTIAL" in root_help.output and "独立复审" in root_help.output
    run_help = runner.invoke(app, ["backtest", "run", "--help"])
    assert run_help.exit_code == 0, run_help.output
    for option in ("--definition", "--staging-dir", "--stock-codes", "--output",
                   "--fail-on-not-certified"):
        assert option in run_help.output
    assert "PARTIAL" in run_help.output
