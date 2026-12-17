"""总收益基准（CSI 官方全收益 + ETF 代理）构建与口径回归（2026-12-18 task-46）。

覆盖：
1. CSI 官方 TR 清洗：去 2004-01-01 假基期（1000/pct 空），保留 2004-12-31 基日；H00016 首日 1011.35 不被误删；
2. Sina 累计分红差分 → 每股事件现金；Sina ETF raw 解析；Yahoo events（dividend/split）解析；
3. ETF 自建全收益：事件日 F=(m*P_ex + D)/P_prev、非事件日 raw 比；open_tr=raw_open*prev_nav/prev_close；首日 1000；
   周末/非交易日事件顺延到下一交易日；拆股乘数（含反向缩股）；
4. 官方 TR open 推导：price_open × 前日 TR_close/price_close；缺价格 → None；CSI csi_open 仅对照不替换；
5. tracking 指标：相同序列 diff=0/TE=0、漂移符号、年度收益；
6. 合成离线端到端 build：官方 4 只 + 399006 用 159915 代理；510300/510050/159915 quality ok；
   510500/512100 raw 尺度跳变标 unusable 且不进主基准/tracking；schema 与无重复契约。

全部纯函数/临时目录，不触正式库、不联网。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
import pytest

from scripts import build_benchmark_tr as bt


# ── 1. CSI 清洗 / 官方 TR open 推导 ─────────────────────────────────
def _csi_raw(trade_date, close, pct, full_name="沪深300全收益指数", open_=None):
    return {"日期": trade_date, "开盘": open_, "最高": None, "最低": None, "收盘": close, "涨跌幅": pct, "指数中文全称": full_name, "指数中文简称": "300收益"}


def test_normalize_csi_tr_drops_fake_base_and_keeps_real_rows():
    raw = pd.DataFrame([
        _csi_raw("2004-01-01", 1000.0, None),
        _csi_raw("2004-12-31", 1000.0, 0.0),
        _csi_raw("2005-01-04", 982.79, None),
        _csi_raw("2005-01-05", 992.56, 1.0),
    ])
    out = bt.normalize_csi_tr(raw)
    assert [str(d) for d in out["trade_date"]] == ["2004-12-31", "2005-01-04", "2005-01-05"]
    assert out["full_name"].iloc[0] == "沪深300全收益指数"
    # H00016 首日不是 1000（1011.35）→ 00-01-01 应保留。
    raw2 = pd.DataFrame([
        _csi_raw("2004-01-01", 1011.35, None, "上证50全收益指数"),
        _csi_raw("2004-01-02", 1011.35, None, "上证50全收益指数"),
        _csi_raw("2004-01-05", 1060.8, None, "上证50全收益指数"),
    ])
    out2 = bt.normalize_csi_tr(raw2)
    assert len(out2) == 3 and str(out2["trade_date"].iloc[0]) == "2004-01-01"


def test_derive_tr_open_from_price_open_and_previous_ratio():
    tr = pd.DataFrame({
        "trade_date": [date(2004, 12, 31), date(2005, 1, 4), date(2005, 1, 5), date(2005, 1, 6)],
        "close": [1000.0, 982.79, 992.56, 983.17],
        "csi_open": [None, None, None, None],
    })
    price = pd.DataFrame({
        "trade_date": [date(2005, 1, 4), date(2005, 1, 5), date(2005, 1, 6)],
        "open": [971.0, 985.0, 996.0], "close": [978.0, 990.0, 985.0],
    })
    out, cross = bt.derive_tr_open(tr, price)
    # 2005-01-04 的 prev(2004-12-31) 无价格 → open None；01-05 起可推导。
    assert pd.isna(out["open"].iloc[0]) and pd.isna(out["open"].iloc[1])
    assert out["open"].iloc[2] == pytest.approx(985.0 * 982.79 / 978.0, abs=1e-6)
    assert out["open"].iloc[3] == pytest.approx(996.0 * 992.56 / 990.0, abs=1e-6)
    assert cross["open_nonnull"] == 2
    assert out["open_source"].iloc[0] == "missing_no_price_open"
    # 有 csi_open 时只做对照（不替换 derived）。
    tr2 = tr.iloc[1:].copy()
    tr2["csi_open"] = [None, 700.0, None]
    out2, cross2 = bt.derive_tr_open(tr2, price)
    assert out2["open"].iloc[1] == pytest.approx(985.0 * 982.79 / 978.0, abs=1e-6)
    assert cross2["csi_open_vs_derived_n"] == 1
    assert cross2["csi_open_vs_derived_max_rel_diff"] is not None and cross2["csi_open_vs_derived_max_rel_diff"] > 0


# ── 2. 输入解析 ────────────────────────────────────────────────────
def test_sina_cumulative_dividends_to_events():
    df = pd.DataFrame({"日期": ["2022-01-19", "2023-01-16", "2024-01-18", "2025-06-18"], "累计分红": [0.536, 0.600, 0.669, 0.757]})
    out = bt.parse_sina_cumulative_dividends(df)
    # first = 0.536（累计起点；实际事件为 2012–2022 累计，测试只用差分语义）；后续差分 .064/.069/.088
    assert list(out["amount"]) == pytest.approx([0.536, 0.064, 0.069, 0.088])
    assert str(out["ex_date"].iloc[0]) == "2022-01-19"
    # 零值/重复日过滤
    df0 = pd.DataFrame({"日期": ["2015-04-15", "2022-08-26", "2024-05-17"], "累计分红": [0.0, 0.0, 0.087]})
    out0 = bt.parse_sina_cumulative_dividends(df0)
    assert list(out0["amount"]) == pytest.approx([0.087])


def test_parse_yahoo_chart_events_dates_and_split():
    ts = int(datetime(2024, 5, 17, tzinfo=UTC).timestamp())
    chart = {
        "chart": {"result": [{
            "timestamp": [ts, ts + 86400],
            "indicators": {"quote": [{"open": [1.0, 1.1], "high": [1.2, 1.2], "low": [0.9, 1.0], "close": [1.1, 1.2], "volume": [10, 20]}],
                           "adjclose": [{"adjclose": [1.0, 1.1]}]},
            "events": {"dividends": {"1": {"date": ts, "amount": 0.087}}, "splits": {"2": {"date": ts, "numerator": 1.145397, "denominator": 1.0}}},
            "meta": {"currency": "CNY"},
        }]}
    }
    parsed = bt.parse_yahoo_chart(chart)
    assert len(parsed["bars"]) == 2
    assert str(parsed["bars"]["trade_date"].iloc[0]) == "2024-05-17"
    assert parsed["dividends"][0]["amount"] == pytest.approx(0.087)
    assert parsed["splits"][0]["numerator"] == pytest.approx(1.145397)


# ── 3. ETF 自建 TR ─────────────────────────────────────────────────
def _bars(rows):
    return pd.DataFrame([{"trade_date": d, "open": o, "high": h, "low": lo, "close": c, "volume": 100} for d, o, h, lo, c in rows])


def test_build_etf_tr_cash_split_and_open_derivation():
    bars = _bars([
        ("2020-01-02", 100.0, 101.0, 99.0, 100.0),
        ("2020-01-03", 99.0, 102.0, 98.0, 102.0),   # 现金 0.5（不存在）
        ("2020-01-06", 102.0, 103.0, 101.0, 103.0),  # 周末事件顺延：应为 01-06（实为 ex_date 当日）
        ("2020-01-07", 103.0, 104.0, 102.0, 104.0),
        ("2020-01-08", 52.0, 54.0, 51.0, 53.0),     # 1:2 拆股 → m=2
    ])
    divs = pd.DataFrame({"ex_date": [date(2020, 1, 6), date(2020, 1, 5)], "amount": [0.5, 0.2]})  # 01-05 周日 → 顺延 01-06；合计 D=.7
    splits = [{"ex_date": date(2020, 1, 8), "numerator": 2.0, "denominator": 1.0}]
    out, cross = bt.build_etf_tr(bars, divs, splits, base=1000.0)
    # 首日 1000；次日非事件 102/100；01-06 事件 F=(1*103 + .7)/102；01-08 拆股 F=(2*53)/104。
    assert out["close"].iloc[0] == pytest.approx(1000.0)
    f1 = 102.0 / 100.0
    f2 = (103.0 + 0.7) / 102.0
    f3 = 104.0 / 103.0
    f4 = (2.0 * 53.0) / 104.0
    navs = [1000.0, 1000.0 * f1, 1000.0 * f1 * f2, 1000.0 * f1 * f2 * f3, 1000.0 * f1 * f2 * f3 * f4]
    assert list(out["close"]) == pytest.approx(navs, abs=1e-6)
    assert list(out["factor"]) == pytest.approx([1.0, f1, f2, f3, f4], abs=1e-9)
    assert out["cash_dividend"].iloc[2] == pytest.approx(0.7)
    assert out["split_multiplier"].iloc[4] == pytest.approx(2.0)
    # open_tr = raw_open * prev_nav / prev_close
    assert out["open"].iloc[0] == pytest.approx(100.0 * 1000.0 / 100.0)
    assert out["open"].iloc[1] == pytest.approx(99.0 * 1000.0 / 100.0)
    assert out["open"].iloc[2] == pytest.approx(102.0 * navs[1] / 102.0)
    assert out["open"].iloc[4] == pytest.approx(52.0 * navs[3] / 104.0)
    # 顺延事件方面：01-05 周日 → 01-06 已应用（D=.7 含 .2）；记录 shifted。
    assert any("2020-01-05" in s for s in cross["shifted_events"])
    assert cross["dividend_events_applied"] == 1 and cross["split_events_applied"] == 1
    assert cross["open_nonnull"] == 5


def test_build_etf_tr_reverse_split_and_adjclose_crosscheck():
    bars = _bars([
        ("2020-01-02", 10.0, 10.0, 10.0, 10.0),
        ("2020-01-03", 20.0, 20.0, 20.0, 20.0),  # 缩股 1:2 → numerator 1, denom 2 → m=.5；价格翻倍
    ])
    out, _ = bt.build_etf_tr(bars, [], [{"ex_date": date(2020, 1, 3), "numerator": 1.0, "denominator": 2.0}])
    assert out["factor"].iloc[1] == pytest.approx(0.5 * 20.0 / 10.0, abs=1e-12)
    assert out["close"].iloc[1] == pytest.approx(1000.0, abs=1e-9)  # 缩股后市值不变
    # adjclose 对照：adj ratio = 1.0（无分红）→ 与 factor 1.0 一致；全收益一致。
    # 缩股后 Yahoo adjclose 应为 10/10（后复权还原 1:2 缩股），比值=1 与 factor=1 一致。
    adj = {date(2020, 1, 2): 10.0, date(2020, 1, 3): 10.0}
    out2, cross = bt.build_etf_tr(bars, [], [{"ex_date": date(2020, 1, 3), "numerator": 1.0, "denominator": 2.0}], adjclose_by_date=adj)
    assert cross["adjclose_max_abs_factor_diff"] == pytest.approx(0.0, abs=1e-12)


# ── 4. tracking / yearly ───────────────────────────────────────────
def _close_series(start_prices):
    return pd.DataFrame({"trade_date": [date(2020, 1, 2 + i) for i in range(len(start_prices))], "close": start_prices})


def test_tracking_metrics_identical_zero_and_drift_positive():
    a = _close_series([100.0, 101.0, 103.0, 102.0, 105.0])
    m = bt.tracking_metrics(a, a, start="2020-01-01")
    assert m["ok"] is True and m["n_days"] == 5
    assert m["tracking_difference_pp_per_year"] == pytest.approx(0.0, abs=1e-9)
    assert m["tracking_error_pct"] == pytest.approx(0.0, abs=1e-9)
    assert m["total_return_a_pct"] == pytest.approx(m["total_return_b_pct"])
    # 每日多 0.1% 累积 → 年化差 > 0；相关系数 1。
    b = _close_series([100.0, 101.0 * 1.001, 103.0 * 1.002, 102.0 * 1.003, 105.0 * 1.004])
    m2 = bt.tracking_metrics(b, a, start="2020-01-01")
    assert m2["tracking_difference_pp_per_year"] > 0
    assert m2["correlation"] == pytest.approx(1.0, abs=1e-6)
    # 日期范围过滤
    m3 = bt.tracking_metrics(a, a, start="2020-01-03", end="2020-01-05")
    assert m3["n_days"] == 3 and m3["start_date"] == "2020-01-03" and m3["end_date"] == "2020-01-05"


def test_yearly_returns_2016_2024():
    dates, a_vals, b_vals = [], [], []
    for y in range(2015, 2026):
        dates += [date(y, 1, 2), date(y, 12, 30)]
        a_vals += [100.0 * (1.1 ** (y - 2015)), 100.0 * (1.1 ** (y - 2015 + 1))]
        b_vals += [100.0 * (1.05 ** (y - 2015)), 100.0 * (1.05 ** (y - 2015 + 1))]
    a = pd.DataFrame({"trade_date": dates, "close": a_vals})
    b = pd.DataFrame({"trade_date": dates, "close": b_vals})
    y = bt.yearly_returns(a, b)
    assert list(y["year"]) == list(range(2016, 2025))
    assert (y["diff_pp"] > 0).all()
    # 2020: a 从 2019-06-30 的 100*1.1^4 到 2020-06-30 100*1.1^5 → +10%；b +5% → diff 5pp。
    row2020 = y[y["year"] == 2020].iloc[0]
    assert row2020["a_return_pct"] == pytest.approx(10.0, abs=1e-6)
    assert row2020["b_return_pct"] == pytest.approx(5.0, abs=1e-6)
    assert row2020["diff_pp"] == pytest.approx(5.0, abs=1e-6)


# ── 5. 合成离线 build ───────────────────────────────────────────────
def _write_offline_fixture(tmp_path: Path):
    out = tmp_path / "bench"
    raw = out / "raw"
    raw.mkdir(parents=True)
    # 价格指数（5 个 target；2020-01-02..01-13 共 8 个“交易日”）
    days = [date(2020, 1, d) for d in (2, 3, 6, 7, 8, 9, 10, 13)]
    price_rows = []
    for code in ["000300", "000905", "000852", "000016", "399006"]:
        for i, d in enumerate(days):
            price_rows.append({"index_code": code, "trade_date": d, "open": 1000.0 + 5 * i - 1.0, "close": 1000.0 + 5 * i})
    price_path = tmp_path / "price.parquet"
    pd.DataFrame(price_rows).to_parquet(price_path, index=False)
    # 官方 TR 缓存：backfilled 2004 基日 + 2020 8 个交易日
    official_names = {"H00300": "沪深300全收益指数", "H00905": "中证小盘500全收益指数", "H00852": "中证1000全收益指数", "H00016": "上证50全收益指数"}
    for code, fname in official_names.items():
        rows = []
        if code in {"H00300", "H00905", "H00852"}:
            rows.append(_csi_raw("2004-01-01", 1000.0, None, fname))
            rows.append(_csi_raw("2004-12-31", 1000.0, 0.0, fname))
        else:
            rows.append(_csi_raw("2004-01-01", 1011.35, None, fname))
        for i, d in enumerate(days):
            rows.append(_csi_raw(str(d), 1000.0 + 4 * i, 0.4, fname))
        pd.DataFrame(rows).to_parquet(raw / f"csi_{code}.parquet", index=False)
    # Sina ETF raw + 累计分红缓存（5 只）
    sina_symbols = ["sh510300", "sh510500", "sh510050", "sz159915", "sh512100"]
    for sina in sina_symbols:
        rows = [{"date": str(d), "open": 1.0 + 0.01 * i, "high": 1.05 + 0.01 * i, "low": 0.95 + 0.01 * i, "close": 1.0 + 0.01 * i, "volume": 1000 + i} for i, d in enumerate(days)]
        pd.DataFrame(rows).to_csv(raw / f"sina_etf_hist_{sina}.csv", index=False)
        if sina == "sh510300":
            pd.DataFrame({"日期": [str(days[2]), str(days[5])], "累计分红": [0.05, 0.08]}).to_csv(raw / f"sina_etf_dividends_{sina}.csv", index=False)
        elif sina == "sh510050":
            pd.DataFrame({"日期": [str(days[3])], "累计分红": [0.03]}).to_csv(raw / f"sina_etf_dividends_{sina}.csv", index=False)
        elif sina == "sz159915":
            pd.DataFrame({"日期": pd.Series([], dtype=str), "累计分红": pd.Series([], dtype=float)}).to_csv(raw / f"sina_etf_dividends_{sina}.csv", index=False)
        else:
            pd.DataFrame({"日期": pd.Series([], dtype=str), "累计分红": pd.Series([], dtype=float)}).to_csv(raw / f"sina_etf_dividends_{sina}.csv", index=False)
    return out, price_path


def test_offline_build_end_to_end_schema_quality_and_proxy_only(tmp_path: Path):
    out, price_path = _write_offline_fixture(tmp_path)
    stats = bt.build(out, price_path, offline=True, write=True)
    main = pd.read_parquet(out / "benchmark_tr.parquet")
    proxy = pd.read_parquet(out / "benchmark_etf_proxy.parquet")
    # 主基准：官方 4 + 399006 代理；不含 510500/512100 行。
    assert set(main["index_code"]) == {"000300", "000905", "000852", "000016", "399006"}
    assert main["is_total_return"].all()
    assert main.groupby("index_code")["is_proxy"].first().to_dict() == {"000300": False, "000905": False, "000852": False, "000016": False, "399006": True}
    assert main.loc[main.index_code == "399006", "proxy_symbol"].unique().tolist() == ["159915.SZ"]
    assert set(main.loc[main.is_proxy, "index_code"]) == {"399006"}
    # 无重复 (index_code, trade_date)；必填列存在；open 为正或 NaN。
    assert not main.duplicated(["index_code", "trade_date"]).any()
    for col in ("index_code", "trade_date", "open", "close", "is_total_return", "is_proxy", "source", "proxy_symbol", "name", "notes", "quality"):
        assert col in main.columns
    assert (main["close"] > 0).all()
    opens = main["open"].dropna()
    assert (opens > 0).all()
    assert main["open"].notna().any()
    # 官方行 quality=official；399006 quality=etf_proxy_tracking_ok。
    q = main.groupby("index_code")["quality"].first().to_dict()
    assert q["000300"].startswith("official_tr")
    assert q["399006"] == "etf_proxy_tracking_ok"
    # proxy 文件：5 只 ETF；510500/512100 标 unusable；510300/510050/159915 usable。
    assert set(proxy["index_code"]) == {"000300", "000905", "000852", "000016", "399006"}
    pq = proxy.groupby("index_code")["quality"].first().to_dict()
    assert pq["000300"] == "etf_proxy_tracking_ok"
    assert pq["000016"] == "etf_proxy_tracking_ok"
    assert pq["399006"] == "etf_proxy_tracking_ok"
    assert pq["000905"] == "etf_proxy_unusable_raw_scale_break"
    assert pq["000852"] == "etf_proxy_unusable_raw_scale_break"
    # 官方 4 只 tracking 均有 official_tr_vs_price_index；proxy vs official 只含 000300/000016；不可用 proxy 显式 unusable。
    comps = {(c["comparison"], c["index_code"]) for c in stats["tracking"]}
    assert ("official_tr_vs_price_index", "000300") in comps
    assert ("official_tr_vs_price_index", "000905") in comps
    assert ("official_tr_vs_price_index", "000852") in comps
    assert ("official_tr_vs_price_index", "000016") in comps
    assert ("etf_proxy_vs_price_index", "000300") in comps and ("etf_proxy_vs_official_tr", "000300") in comps
    assert ("etf_proxy_vs_price_index", "000016") in comps
    assert ("etf_proxy_vs_price_index", "399006") in comps
    assert ("etf_proxy_unusable_raw_scale_break", "000905") in comps
    assert ("etf_proxy_unusable_raw_scale_break", "000852") in comps
    assert ("etf_proxy_vs_official_tr", "000905") not in comps
    # 官方 TR 官方名核实 flags
    assert all(v["name_verified"] for v in stats["coverage"]["official_tr"].values())
    assert (out / "tracking_summary.json").exists() and (out / "tracking_yearly.parquet").exists()
    assert stats["coverage"]["main_benchmark"]["official_targets"] == ["000016", "000300", "000852", "000905"]
    assert stats["coverage"]["main_benchmark"]["proxy_only_targets"] == ["399006"]
