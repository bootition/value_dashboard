"""A/H 溢价分解：股息税 / 流动性 / 交易成本 / 价值陷阱检验"""
from __future__ import annotations

import io
import json
import ssl
import sys
import time
import urllib.request

import duckdb
import numpy as np

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PAIRS = [
    ("601088", "01088", "中国神华"),
    ("600377", "00177", "宁沪高速"),
    ("605499", "09980", "东鹏饮料"),
    ("600660", "03606", "福耀玻璃"),
    ("600585", "00914", "海螺水泥"),
    ("601899", "02899", "紫金矿业"),
    ("000333", "00300", "美的集团"),
]

con = None
for _ in range(10):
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

FX = 0.8510  # 2026-12-04 即期 HKD/CNY（腾讯 whHKDCNY）


def tencent_hk(hk: str) -> dict:
    """腾讯港股快照：取最新价与成交量。"""
    url = f"https://qt.gtimg.cn/q=hk{hk}"
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=20, context=ctx).read().decode("gbk", "ignore")
    body = raw.split('"')[1] if '"' in raw else ""
    f = body.split("~")
    if len(f) < 40:
        return {}
    return {"name": f[1], "price": float(f[3]), "volume_shares": float(f[6] or 0),
            "turnover_hkd": float(f[37] or 0) if len(f) > 37 else 0.0}


print("=" * 118)
print("A/H 溢价分解（2026-12-04 收盘）")
print("=" * 118)

rows = []
for a, h, name in PAIRS:
    pa = con.execute("select trade_date, close, volume from price_daily_raw where stock_code=? "
                     "order by trade_date desc limit 1", [a]).fetchone()
    ph = con.execute("select trade_date, close from hk_price_daily where stock_code=? "
                     "order by trade_date desc limit 1", [h]).fetchone()
    a_px, a_vol = float(pa[1]), float(pa[2] or 0)
    h_px = float(ph[1])
    h_cny = h_px * FX
    prem = a_px / h_cny - 1

    # 最近一次派息（取 CNY 口径，A/H 同一笔分红）
    # TTM DPS：近 12 个月内所有除息日派息求和（单取最后一笔会漏掉中期/末期的一半，
    # 例如神华 2026 年是 0.98 中期 + 1.03 末期，只取最后 = 低估 51%）
    ttm = con.execute("""select sum(dividend_per_share_cny), count(*)
        from hk_dividends where stock_code=? and dividend_per_share_cny is not null
        and ex_date > date '2026-12-04' - interval 12 month""", [h]).fetchone()
    dps_cny = float(ttm[0]) if ttm and ttm[0] else 0.0
    dps_parts = ttm[1] if ttm else 0

    y_a_gross = dps_cny / a_px if a_px else 0.0
    y_h_gross = dps_cny / h_cny if h_cny else 0.0
    y_a_net = y_a_gross * 1.00          # A 股持股 >1 年免红利税
    y_h_net = y_h_gross * (1 - 0.20)    # 港股通个人 20% 代扣

    # 流动性
    try:
        q = tencent_hk(h)
        h_turnover = q.get("price", 0) * q.get("volume_shares", 0)
    except Exception:
        h_turnover = 0.0
    a_turnover = a_px * a_vol
    liq_ratio = a_turnover / h_turnover if h_turnover else float("nan")

    # 价值陷阱检验：近 5 年营收与归母 CAGR
    # 2021 起：2020 年有疫情免通行费/停产，作基年会造出假 CAGR
    # （宁沪 2020 营收 80.3 亿 vs 2019 的 100.8 亿，用 2020 作基年得出 20.36%/年，
    #   而 2024→2025 实际是 232.0 → 202.9 = −12.5%）
    fin = con.execute("""select year(report_date) y, revenue, parent_net_profit
        from income_statement where stock_code=? and month(report_date)=12
        and year(report_date) between 2021 and 2025 order by y""", [a]).fetchall()
    if len(fin) >= 2:
        yrs = fin[-1][0] - fin[0][0]
        r0, r1 = float(fin[0][1] or 0), float(fin[-1][1] or 0)
        n0, n1 = float(fin[0][2] or 0), float(fin[-1][2] or 0)
        rev_cagr = ((r1 / r0) ** (1 / yrs) - 1) * 100 if r0 > 0 and r1 > 0 else float("nan")
        np_cagr = ((n1 / n0) ** (1 / yrs) - 1) * 100 if n0 > 0 and n1 > 0 else float("nan")
        rp, rc = float(fin[-2][1] or 0), float(fin[-1][1] or 0)
        npre, ncur = float(fin[-2][2] or 0), float(fin[-1][2] or 0)
        rev_yoy = (rc / rp - 1) * 100 if rp > 0 else float("nan")
        np_yoy = (ncur / npre - 1) * 100 if npre > 0 else float("nan")
    else:
        rev_cagr = np_cagr = rev_yoy = np_yoy = float("nan")

    rows.append(dict(a=a, h=h, name=name, a_px=a_px, h_px=h_px, h_cny=h_cny, prem=prem * 100,
                     dps=dps_cny, y_a_gross=y_a_gross * 100, y_h_gross=y_h_gross * 100,
                     y_a_net=y_a_net * 100, y_h_net=y_h_net * 100,
                     net_adv=(y_h_net / y_a_net - 1) * 100 if y_a_net else float("nan"),
                     a_turnover=a_turnover / 1e8, h_turnover=h_turnover / 1e8,
                     liq_ratio=liq_ratio, rev_cagr=rev_cagr, np_cagr=np_cagr,
                     rev_yoy=rev_yoy, np_yoy=np_yoy, dps_parts=dps_parts))
    time.sleep(0.25)

rows.sort(key=lambda r: -r["prem"])

print("\n【一】股息税：港股通个人 20% 代扣，A 股持股超 1 年 0%")
print("     数学上，25% 溢价恰好让 A/H 的**税后**股息率相等（1.25 × 0.8 = 1.00）\n")
hdr = ("公司", "溢价%", "TTM DPS", "笔数", "A毛%", "H毛%", "H净%", "H税后优势%", "判定")
print("%-10s %8s %9s %7s %7s %7s %7s %11s  %s" % hdr)
for r in rows:
    verdict = ("H 税后占优" if r["net_adv"] > 3 else
               ("大致持平" if abs(r["net_adv"]) <= 3 else "A 税后占优"))
    print("%-10s %+8.2f %9.4f %7d %7.2f %7.2f %7.2f %+11.1f  %s" % (
        r["name"], r["prem"], r["dps"], r["dps_parts"], r["y_a_gross"], r["y_h_gross"],
        r["y_h_net"], r["net_adv"], verdict))

print("\n【二】流动性：A 股日成交额 vs H 股日成交额（人民币亿元）")
print("%-10s %12s %12s %12s" % ("公司", "A成交额", "H成交额", "A/H 倍数"))
for r in rows:
    print("%-10s %12.2f %12.2f %12.1f" % (r["name"], r["a_turnover"], r["h_turnover"], r["liq_ratio"]))

print("\n【三】价值陷阱检验：2021→2025 CAGR（2020 有疫情免通行费/停产，不可作基年）+ 最新年同比")
print("%-10s %10s %10s %10s %10s  %s" % ("公司", "营收CAGR", "归母CAGR", "营收最新YoY", "归母最新YoY", "判读"))
for r in rows:
    flag = []
    if r["rev_cagr"] == r["rev_cagr"] and r["rev_cagr"] < 3:
        flag.append("营收停滞")
    if r["np_cagr"] == r["np_cagr"] and r["np_cagr"] < 0:
        flag.append("利润下滑")
    if r["rev_cagr"] == r["rev_cagr"] and r["rev_cagr"] >= 10:
        flag.append("营收高增")
    if r["rev_yoy"] == r["rev_yoy"] and r["rev_yoy"] < -3:
        flag.append("营收在降")
    if r["np_yoy"] == r["np_yoy"] and r["np_yoy"] < -3:
        flag.append("利润在降")
    print("%-10s %9.2f%% %9.2f%% %10.2f%% %10.2f%%  %s" % (
        r["name"], r["rev_cagr"], r["np_cagr"], r["rev_yoy"], r["np_yoy"],
        "、".join(flag) or "平稳"))

print("\n【四】交易成本（单边→往返，港股通 vs A 股）")
print("""
  港股通（人民币柜台）：印花税 0.10%（买卖双边）、交易征费 0.0027%、交易费 0.00565%、
    结算费 0.002%（2–100 港元）、券商佣金约 0.03%–0.25%、汇兑成本约 0.05%–0.10%/次
    → 往返合计约 0.30%–0.55%（不含价差）
  A 股：印花税 0.05%（仅卖出）、过户费 0.001%、佣金约 0.025%
    → 往返合计约 0.10%–0.15%（不含价差）
  差额：港股通往返比 A 股多约 0.20%–0.40%
  含义：只有在**持有期足够长、H 税后收益优势能覆盖这 0.2–0.4pp 的一次性成本**时，
       换 H 才划算。以 3% 的税后收益优势计，约需 7–13 个月回本。
""")

print("【五】结论矩阵\n")
print("%-10s %8s %10s %10s %10s  %s" % ("公司", "溢价%", "H税后优势%", "A/H流动性", "营收最新YoY", "结论"))
for r in rows:
    deteriorating = (r["rev_yoy"] == r["rev_yoy"] and r["rev_yoy"] < -3) or (
        r["np_yoy"] == r["np_yoy"] and r["np_yoy"] < -3)
    if r["net_adv"] > 3 and not deteriorating:
        c = "H 值得换（税后占优 + 最新一年未恶化）"
    elif r["net_adv"] > 3:
        c = "H 税后占优，但基本面在退坡 —— 折价可能就是该有的"
    elif r["net_adv"] < -3:
        c = "**A 反而更划算**（H 税后更低）—— 不要盲目 H 优先"
    else:
        c = "大致持平，不必为 H 折腾"
    print("%-10s %+8.2f %+10.1f %10.1f %9.2f%%  %s" % (
        r["name"], r["prem"], r["net_adv"], r["liq_ratio"], r["rev_yoy"], c))

json.dump(rows, open(".planning/r2-second-opinion/ah_premium_decomp.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("\n已保存 .planning/r2-second-opinion/ah_premium_decomp.json")
