"""通用财务数据包生成器：python pack_db.py <code>"""
from __future__ import annotations

import io
import sys
import time

import duckdb
import numpy as np

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
C = sys.argv[1]

con = None
for _ in range(8):
    try:
        con = duckdb.connect("data/valuedashboard.duckdb", read_only=True)
        con.execute("select 1")
        break
    except Exception:
        con = None
        time.sleep(5)
if con is None:
    print("DB LOCKED")
    sys.exit(1)

sh = float(con.execute("select total_shares from stock_meta where stock_code=?", [C]).fetchone()[0]) / 1e8
prow = con.execute("select trade_date, close from price_daily_raw where stock_code=? order by trade_date desc limit 1", [C]).fetchone()
pdate, px = prow[0], float(prow[1])
snap = con.execute("select total_market_cap, pe_ttm, pb_mrq, roe, dividend_yield, payout_ratio, dps from indicator_snapshot where stock_code=?", [C]).fetchone()
mcap, pe, pb, roe, dy = [float(v) for v in snap[:5]]
payout, dps = (float(snap[5]) if snap[5] is not None else float("nan")), (float(snap[6]) if snap[6] is not None else float("nan"))

print("\n" + "=" * 100)
print("## 财务与行情数据（库内 DuckDB，时点 %s）" % pdate)
print("=" * 100)
print("\n### 锚点")
print("现价 %.2f 元 | 市值 %.0f 亿 | 股本 %.3f 亿股" % (px, mcap / 1e8, sh))
print("PE(TTM) %.2f | PB %.3f | ROE %.2f%% | 股息率 %.2f%% | 派息率 %s | 每股分红 %s" % (
    pe, pb, roe * 100, dy * 100,
    "%.1f%%" % (payout * 100) if payout == payout else "NA",
    "%.4f" % dps if dps == dps else "NA"))

rows = con.execute("""select report_date, revenue/1e8, parent_net_profit/1e8, deducted_net_profit/1e8, basic_eps
 from income_statement where stock_code=? order by report_date""", [C]).fetchall()
d = {str(r[0]): r for r in rows}
print("\n### 累计口径（亿元）")
print("%-12s %10s %10s %10s %8s" % ("报告期", "营收", "归母", "扣非", "EPS"))
for k in ["2024-09-30", "2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31",
          "2026-03-31", "2026-06-30", "2026-09-30"]:
    if k in d:
        r = d[k]
        print("%-12s %10.1f %10.1f %10.1f %8.2f" % (k, r[1] or 0, r[2] or 0, r[3] or 0, r[4] or 0))

if "2026-09-30" in d and "2025-12-31" in d and "2025-09-30" in d:
    t_np = d["2026-09-30"][2] + d["2025-12-31"][2] - d["2025-09-30"][2]
    t_rv = d["2026-09-30"][1] + d["2025-12-31"][1] - d["2025-09-30"][1]
    print("\n### TTM（自算：本期 + 上年年报 − 上年同期）")
    print("TTM 营收 %.1f | TTM 归母 %.1f | EPS %.3f" % (t_rv, t_np, t_np / sh))
    if "2024-12-31" in d and "2024-09-30" in d:
        p_np = d["2025-09-30"][2] + d["2024-12-31"][2] - d["2024-09-30"][2]
        p_rv = d["2025-09-30"][1] + d["2024-12-31"][1] - d["2024-09-30"][1]
        print("真实 TTM 同比：营收 %+.2f%% | 归母 %+.2f%%" % ((t_rv / p_rv - 1) * 100, (t_np / p_np - 1) * 100))

print("\n### 年度")
ann = con.execute("""select year(report_date), round(revenue/1e8,1), round(parent_net_profit/1e8,1),
 round(deducted_net_profit/1e8,1), round(basic_eps,2) from income_statement
 where stock_code=? and month(report_date)=12 order by report_date""", [C]).fetchall()
print("%-6s %10s %10s %10s %8s" % ("年", "营收", "归母", "扣非", "EPS"))
for r in ann:
    print("%-6s %10s %10s %10s %8s" % r)

print("\n### 单季（由累计差分）")
qs = con.execute("""select report_date, revenue/1e8, parent_net_profit/1e8, deducted_net_profit/1e8
 from income_statement where stock_code=? and report_date>='2025-03-31' order by report_date""", [C]).fetchall()
py = {}
for r in qs:
    y, m = r[0].year, r[0].month
    p = py.get(y, (0.0, 0.0, 0.0))
    print("%s  单季营收 %8.1f  单季归母 %7.2f  单季扣非 %7.2f" % (r[0], r[1] - p[0], r[2] - p[1], (r[3] or 0) - p[2]))
    py[y] = (r[1], r[2], r[3] or 0)

print("\n### 资产负债（亿元）")
bs = con.execute("""select report_date, total_assets/1e8, total_liabilities/1e8, total_equity_parent/1e8,
 monetary_funds/1e8, minority_interest/1e8 from balance_sheet where stock_code=? and report_date>='2025-12-31' order by report_date""", [C]).fetchall()
for r in bs:
    print("  %s 总资产 %.0f 负债 %.0f 归母权益 %.0f 货币资金 %.1f 少数股东 %.1f" % tuple(x if x is not None else 0 for x in r))

print("\n### 现金流（亿元）")
try:
    cf = con.execute("""select report_date, net_cash_flow_operating/1e8, net_cash_flow_investing/1e8, net_cash_flow_financing/1e8
     from cash_flow where stock_code=? and report_date>='2025-09-30' order by report_date""", [C]).fetchall()
    for r in cf:
        print("  %s 经营 %8.1f 投资 %8.1f 筹资 %8.1f" % tuple(x if x is not None else 0 for x in r))
except Exception as e:
    print("  现金流不可用：", str(e)[:100])

print("\n### 分品类/分部收入")
try:
    bb = con.execute("""select report_date, breakdown_type, item_name, revenue/1e8, revenue_ratio*100
     from business_breakdown where stock_code=? order by report_date desc, breakdown_type, revenue desc limit 40""", [C]).fetchall()
    cur = None
    for r in bb:
        if r[0] != cur:
            cur = r[0]
            print("  [%s]" % r[0])
        print("    type=%s  %-26s 收入 %8.2f 亿 占比 %5.1f%%" % (r[1], str(r[2])[:26], r[3] or 0, r[4] or 0))
except Exception as e:
    print("  business_breakdown 不可用：", str(e)[:100])

print("\n### 分红历史")
try:
    dv = con.execute("select ex_date, dividend_per_share from dividends where stock_code=? order by ex_date desc limit 8", [C]).fetchall()
    for r in dv:
        print("  %s 每股派 %.4f" % (r[0], float(r[1])))
except Exception as e:
    print("  分红不可用：", str(e)[:100])

print("\n### 估值分位（PE/PB，用 price_daily_raw × 同日股本）")
hist = con.execute("select trade_date, close from price_daily_raw where stock_code=? order by trade_date", [C]).df()
fin = con.execute("""select report_date, parent_net_profit np, total_equity_parent eq from (
 select i.report_date, i.parent_net_profit, b.total_equity_parent,
   row_number() over (partition by i.report_date order by b.report_date desc) rn
 from income_statement i join balance_sheet b on b.stock_code=i.stock_code and b.report_date<=i.report_date
 where i.stock_code=?) where rn=1 and month(report_date)=12 order by report_date""", [C]).df()
fm = {int(x.report_date.year): (float(x.np), float(x.eq)) for x in fin.itertuples()}
for w, days in [("3y", 750), ("5y", 1250), ("10y", 2500), ("full", 99999)]:
    pes, pbs = [], []
    for t in hist.tail(days).itertuples():
        y = t.trade_date.year
        if (y - 1) in fm:
            e = fm[y - 1][0] / (sh * 1e8)
            b = fm[y - 1][1] / (sh * 1e8)
            if e > 0 and b > 0:
                pes.append(float(t.close) / e)
                pbs.append(float(t.close) / b)
    if pes:
        print("  %-5s n=%4d | PE 中位 %6.2f 当前 %.2f 分位 %5.1f%% | PB 中位 %5.2f 当前 %.3f 分位 %5.1f%%" % (
            w, len(pes), np.median(pes), pe, (np.array(pes) < pe).mean() * 100,
            np.median(pbs), pb, (np.array(pbs) < pb).mean() * 100))
