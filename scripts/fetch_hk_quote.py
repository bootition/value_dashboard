"""A/H 两地实时快照：A 股价格 + H 股价格 + HKD/CNY 汇率 + 溢价率。

为什么有这个东西
----------------
`data/valuedashboard.duckdb` 的 `ah_market_snapshot` 是一次性快照（as_of 停在
2026-11-16，价格日 2026-11-13），H 股报价没有增量更新链，A/H 溢价率越放越不准。
本脚本是**只读取数器**：不写库、不加依赖（仅标准库），一次请求同时拿 A 股和 H 股
现价，再取 HKD/CNY 即期，现场算溢价，用于校验 `ah_market_snapshot` 的结论是否
还成立。

数据源（2026-12-04 全部实测通过，见 docs/evidence/hk-data-research-2026-12-04.md）
----------------------------------------------------------------------------
1. **主源 腾讯** `https://qt.gtimg.cn/q=hk03606,sh600660,...` —— 单请求可批量，
   GBK 编码，字段[3]=最新价、[30]="2026/12/04 16:08:17"（含港股收市竞价后的
   16:08 时点），A 股/H 股同一套字段位。
2. **fallback-1 东财 A/H 比价批量** `push2.eastmoney.com/api/qt/clist/get?fs=b:DLMK0101`
   —— 一次拿全市场 211 只 A/H（pz 上限 100，共 3 页），H 价 = `f2/1000`、
   A 价 = `f186/100`、`f188` 是东财自己的溢价%（×100）、`f124` 是更新 epoch。
   不逐只请求 → 不受单只接口限流影响，是当天最稳的兜底。
3. **fallback-2 东财单只** `push2.eastmoney.com/api/qt/stock/get?secid=<mkt>.<code>`
   —— 港股 mkt=116、沪市 1、深市 0；价格 = f43 / 10**f59，时间 f86 是 epoch 秒
   （HKT）。实测有 IP 级限流：连续打十几次后返回 `RemoteDisconnected`，冷却后才
   恢复，所以只当 fallback 且逐只 0.4s 间隔。
4. **兜底 新浪** `https://hq.sinajs.cn/list=hk03606` —— **必须带
   `Referer: https://finance.sina.com.cn`，否则 403**。港股字段[6]=最新价、
   [17]/[18]=日期/时间；A 股字段位不同（[3]=现价、[30]/[31]=日期/时间）。
   ⚠️ 港股这条在新浪的时点停在**收市竞价前**（实测 16:05~16:07，同一分钟腾讯/
   东财都是 16:08 的竞价后价，价格差可达 0.9%），只适合作最后兜底。

汇率（HKD/CNY，同为实测可用）
----------------------------
1. 腾讯 `https://qt.gtimg.cn/q=whHKDCNY` → 字段[3] 即期、[5]=yyyyMMddHHMMSS；
2. 新浪 `https://hq.sinajs.cn/list=fx_shkdcny`（需 Referer）→ 字段[8]=最新；
3. 兜底 frankfurter.dev（ECB 参考价，T-1，只给 date）。

⚠️ 口径提醒：库内 `fx_rate_daily`（source=boc_sina）存的是**中行折算价**，
2026-12-04 = 0.85600，而即期是 0.8510、央行中间价 0.85596 —— 两者差 0.5%
会让溢价率整体偏 0.5 个百分点。东财自己的「A/H 比价」用的就是即期，本脚本
默认用即期，`--fx-source boc` 可切到中行折算价口径。

用法
----
    python scripts/fetch_hk_quote.py                          # 默认 7 家 A/H
    python scripts/fetch_hk_quote.py --a-codes 600660,601899
    python scripts/fetch_hk_quote.py --json out.json          # 另存 JSON
    python scripts/fetch_hk_quote.py --proxy http://127.0.0.1:10808

退出码：0 = 全部取到；1 = 有行缺 H 价或缺汇率（缺的行会带 warning，绝不补零）。
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.financial_period import CN_TZ  # noqa: E402  （RG1 时区单源）

# ---------------------------------------------------------------------------
# 内置代码映射（2026-12-04 逐个实测：腾讯+新浪+东财三方返回的中文简称一致）
# a_code -> (hk_code, a_name, hk_name_in_source)
# ---------------------------------------------------------------------------
AH_HK_MAP: dict[str, tuple[str, str, str]] = {
    "600660": ("03606", "福耀玻璃", "福耀玻璃"),
    "605499": ("09980", "东鹏饮料", "东鹏饮料"),
    "600377": ("00177", "宁沪高速", "江苏宁沪高速公路"),
    "600585": ("00914", "海螺水泥", "海螺水泥"),
    "000333": ("00300", "美的集团", "美的集团"),
    "601088": ("01088", "中国神华", "中国神华"),
    "601899": ("02899", "紫金矿业", "紫金矿业"),
}

DEFAULT_A_CODES: list[str] = list(AH_HK_MAP)
# 纯 A（无 H）：只做说明，不参与 A/H 溢价
PURE_A_ONLY: dict[str, str] = {"600007": "中国国贸", "601169": "北京银行"}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
SINA_HEADERS = {**BASE_HEADERS, "Referer": "https://finance.sina.com.cn"}
DEFAULT_TIMEOUT = 10.0
DEFAULT_RETRIES = 3
RETRY_SLEEP = 1.2
FALLBACK_PROXY_DEFAULT = "http://127.0.0.1:10808"
FALLBACK_PROXY = FALLBACK_PROXY_DEFAULT
_SSL_CTX = ssl.create_default_context()


# ---------------------------------------------------------------------------
# HTTP 层：超时 + 重试 + UA + 直连/代理自动切换
# ---------------------------------------------------------------------------
def _decode(raw: bytes, content_encoding: str | None) -> bytes:
    enc = (content_encoding or "").lower()
    if "gzip" in enc:
        return gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    if "deflate" in enc:
        return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _build_openers(
    proxy: str | None,
) -> list[tuple[str, urllib.request.OpenerDirector]]:
    """返回 (标签, opener) 尝试顺序：显式 proxy > 直连 > 本机 10808。

    本机实际情况（2026-12-04 实测）：腾讯/新浪/东财都**直连可用**；代理也能用，
    所以直连排前面，代理只当兜底，避免代理挂了整条链失败。
    """
    direct = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_SSL_CTX),
        urllib.request.ProxyHandler({}),
    )
    via_proxy = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_SSL_CTX),
        urllib.request.ProxyHandler({"http": FALLBACK_PROXY, "https": FALLBACK_PROXY}),
    )
    if proxy:
        forced = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=_SSL_CTX),
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
        )
        return [("proxy", forced), ("direct", direct)]
    return [("direct", direct), ("proxy", via_proxy)]


def http_get(
    url: str,
    headers: dict[str, str] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    proxy: str | None = None,
    charset: str = "utf-8",
) -> tuple[str, str]:
    """GET 一个 URL，返回 (text, route)。任何异常都抛出最后一条，由调用方降级。"""
    hdrs = dict(BASE_HEADERS)
    if headers:
        hdrs.update(headers)
    last_exc: Exception | None = None
    attempts = 0
    for route, opener in _build_openers(proxy):
        for attempt in range(1, retries + 1):
            attempts += 1
            req = urllib.request.Request(url, headers=hdrs)
            try:
                with opener.open(req, timeout=timeout) as resp:
                    raw = _decode(resp.read(), resp.headers.get("Content-Encoding"))
                for enc in (charset, "utf-8", "gb18030", "latin-1"):
                    try:
                        return raw.decode(enc), route
                    except UnicodeDecodeError:
                        continue
                return raw.decode("latin-1"), route
            except urllib.error.HTTPError as exc:
                last_exc = exc
                # 403/404 这类不是超时问题，重试无意义，直接换下一个 route
                if exc.code in (403, 404, 400, 401):
                    break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
            if attempt < retries:
                time.sleep(RETRY_SLEEP * attempt)
    raise RuntimeError(f"GET failed after {attempts} attempts: {url}: {last_exc}")


# ---------------------------------------------------------------------------
# 源 1：腾讯 qt.gtimg.cn（主源；A 股与 H 股共用字段位）
# ---------------------------------------------------------------------------
def _tencent_symbol(a_code: str, hk_code: str) -> tuple[str, str]:
    if a_code.startswith(("6", "9")):
        return f"sh{a_code}", f"hk{hk_code}"
    return f"sz{a_code}", f"hk{hk_code}"


def _parse_tencent_datetime(text: str) -> str | None:
    """腾讯时间戳 -> ISO 日期。

    港股：[30] = '2026/12/04 16:08:17'（收市竞价后的 16:08 时点）；
    A 股：[30] = '20261204161500'（紧凑 14 位）。两种都要认。
    """
    text = (text or "").strip()
    if len(text) >= 8 and text[:8].isdigit():
        return f"{text[0:4]}-{text[4:6]}-{text[6:8]}"
    if len(text) >= 10:
        try:
            return datetime.strptime(text[:10], "%Y/%m/%d").date().isoformat()
        except ValueError:
            return None
    return None


def _parse_tencent_payload(text: str, route: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("v_") or '="' not in line:
            continue
        head, _, payload = line.partition('="')
        payload = payload.rstrip('";')
        fields = payload.split("~")
        if len(fields) < 35:
            continue
        sym = head[2:]  # 去掉前缀 v_
        market = "HK" if sym.startswith("hk") else "A"
        code = sym[2:]
        out[code] = {
            "market": market,
            "name": fields[1],
            "price": _to_float(fields[3]),
            "prev_close": _to_float(fields[4]),
            "date": _parse_tencent_datetime(fields[30]),
            "ts": fields[30],
            "source": "tencent",
            "route": route,
        }
    return out


def fetch_quotes_tencent(pairs: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """批量取 A+H 报价。返回 {code: {price, date, name, ts, market}}，code 为原始代码。"""
    symbols: list[str] = []
    for a_code, hk_code in pairs:
        sym_a, sym_h = _tencent_symbol(a_code, hk_code)
        symbols.extend([sym_a, sym_h])
    url = "https://qt.gtimg.cn/q=" + ",".join(symbols)
    text, route = http_get(url, charset="gbk")
    return _parse_tencent_payload(text, route)


def fetch_a_quotes_tencent(a_codes: list[str]) -> dict[str, dict[str, Any]]:
    """只取 A 股（用于没有 H 股的纯 A 公司，或映射表外的代码）。"""
    if not a_codes:
        return {}
    symbols = [_tencent_symbol(code, code)[0] for code in a_codes]
    url = "https://qt.gtimg.cn/q=" + ",".join(symbols)
    text, route = http_get(url, charset="gbk")
    return _parse_tencent_payload(text, route)


# ---------------------------------------------------------------------------
# 源 2：东财 push2（fallback；单只请求，有 IP 限流，必须 slow）
# ---------------------------------------------------------------------------
def _em_secid(code: str) -> str:
    if len(code) == 5 and code.isdigit():  # 港股
        return f"116.{code}"
    if code.startswith(("6", "9")):
        return f"1.{code}"
    return f"0.{code}"


def fetch_quotes_em_ah_compare(pairs: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """东财「A/H 比价」批量接口（fs=b:DLMK0101）——一次拿全市场 211 只 A/H。

    这个接口不需要逐只请求，所以不受 push2 `stock/get` 的 IP 限流影响；代价是
    整数缩放有坑（实测 2026-12-04）：**H 价 = f2/1000、A 价 = f186/100、
    比价 = f189/100、溢价% = f188/100**，f152 不是小数位数（别拿它当 10 的幂）。
    返回的 code 覆盖 hk_code 与 a_code 两种键，便于直接回填。
    """
    wanted_h = {h for _, h in pairs}
    out: dict[str, dict[str, Any]] = {}
    for page in (1, 2, 3):
        url = "https://push2.eastmoney.com/api/qt/clist/get?" + urllib.parse.urlencode(
            {
                "np": "1",
                "fltt": "1",
                "invt": "2",
                "fs": "b:DLMK0101",
                "fields": "f12,f191,f14,f193,f2,f186,f189,f188,f124",
                "fid": "f12",
                "pn": str(page),
                "pz": "100",
                "po": "1",
                "dect": "1",
                "wbp2u": "|0|0|0|web",
            }
        )
        try:
            text, route = http_get(url, timeout=15)
            rows = json.loads(text)["data"].get("diff") or []
        except Exception:  # noqa: BLE001
            break
        for row in rows:
            hk_code = str(row.get("f12") or "")
            if hk_code not in wanted_h:
                continue
            hk_px = _to_float(row.get("f2"))
            a_px = _to_float(row.get("f186"))
            if not hk_px or not a_px:
                continue
            ts = row.get("f124")
            date = ts_text = None
            if isinstance(ts, (int, float)) and ts > 0:
                dt = datetime.fromtimestamp(int(ts), tz=CN_TZ)
                date, ts_text = dt.date().isoformat(), dt.strftime("%Y-%m-%d %H:%M:%S")
            quote = {
                "price": hk_px / 1000.0,
                "date": date,
                "ts": ts_text,
                "source": "eastmoney_ah_compare",
                "route": route,
            }
            out[hk_code] = {**quote, "market": "HK", "name": row.get("f14"),
                            "prev_close": None, "em_premium_pct": _scale(row.get("f188"), 2)}
            a_code = str(row.get("f191") or "")
            if a_code:
                out[a_code] = {**quote, "market": "A", "name": row.get("f193") or row.get("f14"),
                               "prev_close": None, "price": a_px / 100.0,
                               "em_premium_pct": _scale(row.get("f188"), 2)}
        if len(rows) < 100:
            break
        time.sleep(0.4)
    return out


def fetch_quote_eastmoney(code: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any] | None:
    url = (
        "https://push2.eastmoney.com/api/qt/stock/get?"
        + urllib.parse.urlencode(
            {
                "secid": _em_secid(code),
                "fields": "f43,f57,f58,f59,f60,f86",
                "invt": "2",
                "fltt": "1",
            }
        )
    )
    try:
        text, route = http_get(url, retries=2, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    data = payload.get("data") or {}
    if not data or data.get("f43") in (None, "-"):
        return None
    dec = int(data.get("f59") or 2)
    price = _to_float(data.get("f43"))
    if price is None:
        return None
    price = price / (10**dec)
    ts = data.get("f86")
    date = None
    ts_text = None
    if isinstance(ts, (int, float)) and ts > 0:
        dt = datetime.fromtimestamp(int(ts), tz=CN_TZ)
        date = dt.date().isoformat()
        ts_text = dt.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "market": "HK" if len(code) == 5 else "A",
        "name": data.get("f58"),
        "price": price,
        "prev_close": _scale(data.get("f60"), dec),
        "date": date,
        "ts": ts_text,
        "source": "eastmoney",
        "route": route,
    }


# ---------------------------------------------------------------------------
# 源 3：新浪 hq.sinajs.cn（兜底；必须 Referer；港股/A 股字段位不同）
# ---------------------------------------------------------------------------
def fetch_quotes_sina(pairs: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    symbols: list[str] = []
    for a_code, hk_code in pairs:
        sym_a, sym_h = _tencent_symbol(a_code, hk_code)
        symbols.extend([sym_a, sym_h])
    url = "https://hq.sinajs.cn/list=" + ",".join(symbols)
    text, route = http_get(url, SINA_HEADERS, charset="gb18030")

    out: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("var hq_str_") or '="' not in line:
            continue
        head, _, payload = line.partition('="')
        payload = payload.rstrip('";')
        if not payload:
            continue
        fields = payload.split(",")
        sym = head[len("var hq_str_") :]
        code = sym[2:]
        if sym.startswith("hk"):
            if len(fields) < 19:
                continue
            out[code] = {
                "market": "HK",
                "name": fields[1],
                "price": _to_float(fields[6]),
                "prev_close": _to_float(fields[3]),
                "date": _norm_slash_date(fields[17]),
                "ts": f"{fields[17]} {fields[18]}",
                "source": "sina",
                "route": route,
            }
        else:
            if len(fields) < 32:
                continue
            out[code] = {
                "market": "A",
                "name": fields[0],
                "price": _to_float(fields[3]),
                "prev_close": _to_float(fields[2]),
                "date": _norm_slash_date(fields[30]),
                "ts": f"{fields[30]} {fields[31]}",
                "source": "sina",
                "route": route,
            }
    return out


# ---------------------------------------------------------------------------
# 汇率 HKD/CNY
# ---------------------------------------------------------------------------
def fetch_fx_tencent() -> dict[str, Any] | None:
    """腾讯 whHKDCNY：字段[3]=即期，[5]=yyyyMMddHHMMSS，[21]=日期。"""
    try:
        text, route = http_get("https://qt.gtimg.cn/q=whHKDCNY", charset="gbk")
    except Exception:  # noqa: BLE001
        return None
    if '="' not in text:
        return None
    payload = text.split('="', 1)[1].rstrip('";\n')
    fields = payload.split("~")
    if len(fields) < 6:
        return None
    rate = _to_float(fields[3])
    if not rate:
        return None
    date = None
    stamp = fields[5].strip()
    if len(stamp) >= 8 and stamp[:8].isdigit():
        date = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}"
    return {"fx_hkd_cny": rate, "fx_date": date, "fx_source": "tencent_whHKDCNY",
            "fx_ts": stamp, "fx_route": route}


def fetch_fx_sina() -> dict[str, Any] | None:
    """新浪 fx_shkdcny：字段[8]=最新价，末尾字段=日期。"""
    try:
        text, route = http_get("https://hq.sinajs.cn/list=fx_shkdcny", SINA_HEADERS,
                               charset="gb18030")
    except Exception:  # noqa: BLE001
        return None
    if '="' not in text:
        return None
    payload = text.split('="', 1)[1].rstrip('";\n')
    fields = payload.split(",")
    if len(fields) < 9:
        return None
    rate = _to_float(fields[8]) or _to_float(fields[1])
    if not rate:
        return None
    date = None
    for token in reversed(fields):
        norm = _norm_slash_date(token)
        if norm:
            date = norm
            break
    return {"fx_hkd_cny": rate, "fx_date": date, "fx_source": "sina_fx_shkdcny",
            "fx_ts": fields[0], "fx_route": route}


def fetch_fx_ecb() -> dict[str, Any] | None:
    """兜底：frankfurter.dev（ECB 参考价，T-1，无盘中）。"""
    try:
        text, route = http_get(
            "https://api.frankfurter.dev/v1/latest?base=HKD&symbols=CNY", retries=2
        )
        payload = json.loads(text)
    except Exception:  # noqa: BLE001
        return None
    rate = _to_float((payload.get("rates") or {}).get("CNY"))
    if not rate:
        return None
    return {"fx_hkd_cny": rate, "fx_date": payload.get("date"),
            "fx_source": "frankfurter_ecb", "fx_ts": payload.get("date"), "fx_route": route}


def fetch_fx_boc() -> dict[str, Any] | None:
    """中国银行牌价页「港币」行的中行折算价（= 库内 fx_rate_daily 的 boc_sina 口径）。

    页面单位是「人民币元 / 100 港元」（实测 2026-12-04 = 85.60），除以 100 得 0.856。
    """
    try:
        text, route = http_get(
            "https://www.boc.cn/sourcedb/whpj/", {"Referer": "https://www.boc.cn/"}
        )
    except Exception:  # noqa: BLE001
        return None
    match = re.search(r"data-currency='港币'(.*?)</tr>", text, flags=re.S)
    if not match:
        return None
    cells = [
        re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cell)).strip()
        for cell in re.findall(r"<td[^>]*>(.*?)</td>", match.group(1), flags=re.S)
    ]
    if len(cells) < 6:
        return None
    quoted = _to_float(cells[5])  # 中行折算价，每 100 港元
    if not quoted:
        return None
    rate = quoted / 100.0 if quoted > 10 else quoted
    stamp = cells[6] if len(cells) > 6 else ""
    quote_date = _norm_slash_date(stamp[:10])
    return {"fx_hkd_cny": rate, "fx_date": quote_date, "fx_source": "boc_cn_zhuanSuanJia",
            "fx_ts": stamp, "fx_route": route}


FX_CHAIN = {
    "spot": (fetch_fx_tencent, fetch_fx_sina, fetch_fx_ecb),
    "boc": (fetch_fx_boc, fetch_fx_tencent, fetch_fx_sina, fetch_fx_ecb),
}


def fetch_fx(prefer: str = "spot") -> dict[str, Any]:
    errors: list[str] = []
    for fn in FX_CHAIN.get(prefer, FX_CHAIN["spot"]):
        got = fn()
        if got:
            got["fx_errors"] = errors
            return got
        errors.append(f"{fn.__name__}: unavailable")
    return {"fx_hkd_cny": None, "fx_date": None, "fx_source": None,
            "fx_errors": errors}


# ---------------------------------------------------------------------------
# 主函数
# ---------------------------------------------------------------------------
@dataclass
class AHSnapshot:
    a_code: str
    hk_code: str
    a_price: float | None
    a_date: str | None
    hk_price: float | None
    hk_date: str | None
    fx_hkd_cny: float | None
    premium_pct: float | None
    a_name: str | None = None
    hk_name: str | None = None
    hk_price_cny: float | None = None
    quote_source: str | None = None
    fx_source: str | None = None
    fx_date: str | None = None
    warnings: list[str] = field(default_factory=list)


def fetch_ah_snapshot(a_codes: list[str], *, fx_prefer: str = "spot",
                      proxy: str | None = None) -> list[dict]:
    """返回 [{a_code, hk_code, a_price, a_date, hk_price, hk_date, fx_hkd_cny, premium_pct, ...}]。

    纯 A（无 H）代码也会返回，但 hk_price/premium 为 None，并带 warning。
    """
    global FALLBACK_PROXY
    # 每次调用都重置，避免上一次的 --proxy 影响下一次（无 proxy 时回到默认兜底代理）
    FALLBACK_PROXY = proxy or FALLBACK_PROXY_DEFAULT

    pairs: list[tuple[str, str]] = []
    for code in a_codes:
        entry = AH_HK_MAP.get(code)
        if not entry:
            continue
        pairs.append((code, entry[0]))

    # --- 报价：腾讯批量 → 东财 A/H 比价批量 → 东财单只 → 新浪批量 ---
    quotes: dict[str, dict[str, Any]] = {}
    ladder: list[str] = []
    if pairs:
        try:
            quotes = fetch_quotes_tencent(pairs)
            if quotes:
                ladder.append("tencent")
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] tencent batch failed: {exc}", file=sys.stderr)
            quotes = {}

    def _incomplete(store: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
        return [p for p in pairs if p[0] not in store or p[1] not in store]

    missing = _incomplete(quotes)
    if missing:
        try:
            got = fetch_quotes_em_ah_compare(pairs)
            if got:
                ladder.append("eastmoney_ah_compare")
                quotes.update(got)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] eastmoney ah_compare failed: {exc}", file=sys.stderr)

    missing = _incomplete(quotes)
    for a_code, hk_code in missing:
        for code in (hk_code, a_code):
            if code in quotes:
                continue
            got = fetch_quote_eastmoney(code)
            if got:
                quotes[code] = got
                if "eastmoney" not in ladder:
                    ladder.append("eastmoney")
            time.sleep(0.4)  # 东财限流：≤2 req/s

    still_missing = _incomplete(quotes)
    if still_missing:
        try:
            got = fetch_quotes_sina(still_missing)
            if got:
                ladder.append("sina")
                quotes.update(got)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] sina batch failed: {exc}", file=sys.stderr)
    if ladder:
        print(f"[sources] quote ladder used: {' -> '.join(ladder)}", file=sys.stderr)

    # --- 纯 A / 未映射代码：单独取 A 价，H 腿留空（不伪造溢价）---
    a_only_codes = [c for c in a_codes if c not in AH_HK_MAP]
    a_only_quotes: dict[str, dict[str, Any]] = {}
    if a_only_codes:
        try:
            a_only_quotes = fetch_a_quotes_tencent(a_only_codes)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] tencent A-only batch failed: {exc}", file=sys.stderr)

    # --- 汇率 ---
    fx = fetch_fx(fx_prefer)

    snapshots: list[dict] = []
    for a_code in a_codes:
        entry = AH_HK_MAP.get(a_code)
        if not entry:
            qa_only = a_only_quotes.get(a_code) or {}
            snapshots.append(
                asdict(
                    AHSnapshot(
                        a_code=a_code, hk_code="",
                        a_price=qa_only.get("price"), a_date=qa_only.get("date"),
                        hk_price=None, hk_date=None, fx_hkd_cny=fx.get("fx_hkd_cny"),
                        premium_pct=None, a_name=qa_only.get("name"),
                        quote_source=qa_only.get("source"),
                        fx_source=fx.get("fx_source"), fx_date=fx.get("fx_date"),
                        warnings=[
                            f"not in AH_HK_MAP; pure-A or unmapped "
                            f"({PURE_A_ONLY.get(a_code, 'unknown')}) -> no H leg, "
                            f"premium not computable"
                        ],
                    )
                )
            )
            continue
        hk_code, a_name, hk_name_expected = entry
        qa = quotes.get(a_code) or {}
        qh = quotes.get(hk_code) or {}
        warn: list[str] = []
        if not qa:
            warn.append("a_quote_missing")
        if not qh:
            warn.append("hk_quote_missing")
        if len({qa.get("source"), qh.get("source")}) > 1:
            warn.append(f"mixed_sources a={qa.get('source')} hk={qh.get('source')}")

        a_price = qa.get("price")
        hk_price = qh.get("price")
        fx_rate = fx.get("fx_hkd_cny")
        premium = None
        hk_price_cny = None
        if a_price and hk_price and fx_rate:
            hk_price_cny = round(hk_price * fx_rate, 6)
            premium = round((a_price / hk_price_cny - 1.0) * 100.0, 4)
        else:
            warn.append("premium_not_computable")

        hk_name = qh.get("name")
        if hk_name and hk_name_expected not in hk_name and hk_name not in hk_name_expected:
            warn.append(f"hk_name_mismatch got={hk_name!r} expected~{hk_name_expected!r}")
        if qa.get("date") and qh.get("date") and qa["date"] != qh["date"]:
            warn.append(f"date_mismatch a={qa['date']} hk={qh['date']}")

        snapshots.append(
            asdict(
                AHSnapshot(
                    a_code=a_code,
                    hk_code=hk_code,
                    a_price=a_price,
                    a_date=qa.get("date"),
                    hk_price=hk_price,
                    hk_date=qh.get("date"),
                    fx_hkd_cny=fx_rate,
                    premium_pct=premium,
                    a_name=qa.get("name") or a_name,
                    hk_name=hk_name,
                    hk_price_cny=hk_price_cny,
                    quote_source="+".join(
                        sorted({qa.get("source") or "?", qh.get("source") or "?"})
                    ),
                    fx_source=fx.get("fx_source"),
                    fx_date=fx.get("fx_date"),
                    warnings=warn,
                )
            )
        )
    return snapshots


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _to_float(value: Any) -> float | None:
    try:
        out = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return out


def _scale(value: Any, dec: int) -> float | None:
    raw = _to_float(value)
    return None if raw is None else raw / (10**dec)


def _norm_slash_date(text: str | None) -> str | None:
    text = (text or "").strip()
    if len(text) >= 10 and text[4] == "/" and text[7] == "/":
        return text.replace("/", "-")
    if len(text) == 10 and text[4] == "-":
        return text
    return None


def _fmt(value: Any, pattern: str = "{:.3f}") -> str:
    return "-" if value is None else pattern.format(value)


def print_table(rows: list[dict]) -> None:
    header = (
        f"{'A 代码':<9}{'H 代码':<8}{'名称':<10}"
        f"{'A 价(CNY)':>11}{'A 日期':>12}{'H 价(HKD)':>11}{'H 日期':>12}"
        f"{'汇率':>9}{'溢价率%':>10}  源"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['a_code']:<9}{row['hk_code']:<8}{(row['a_name'] or '-'):<10}"
            f"{_fmt(row['a_price'], '{:.2f}'):>11}{str(row['a_date'] or '-'):>12}"
            f"{_fmt(row['hk_price']):>11}{str(row['hk_date'] or '-'):>12}"
            f"{_fmt(row['fx_hkd_cny'], '{:.4f}'):>9}"
            f"{_fmt(row['premium_pct'], '{:+.2f}'):>10}  {row['quote_source'] or '-'}"
        )
        if row["warnings"]:
            print(f"{'':<9}  ! warnings: {', '.join(row['warnings'])}")
    print("-" * len(header))
    srcs = {r["fx_source"] for r in rows if r["fx_source"]}
    fxs = {r["fx_date"] for r in rows if r["fx_date"]}
    print(f"汇率来源: {', '.join(sorted(srcs)) or '-'} / 汇率日期: {', '.join(sorted(fxs)) or '-'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A/H 快照取数（A 价 + H 价 + HKD/CNY + 溢价率）")
    parser.add_argument("--a-codes", default="", help="逗号分隔的 A 股代码，默认 7 家 A/H")
    parser.add_argument("--json", default="", help="把结果另存为 JSON 的路径")
    parser.add_argument("--fx-source", choices=("spot", "boc"), default="spot",
                        help="spot=即期（默认，与东财 A/H 比价一致）；boc=中行牌价口径")
    parser.add_argument("--proxy", default="", help="强制使用该 HTTP 代理，如 http://127.0.0.1:10808")
    args = parser.parse_args(argv)

    codes = (
        [c.strip() for c in args.a_codes.split(",") if c.strip()]
        if args.a_codes
        else list(DEFAULT_A_CODES)
    )
    rows = fetch_ah_snapshot(codes, fx_prefer=args.fx_source, proxy=args.proxy or None)
    print_table(rows)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "generated_at": datetime.now(CN_TZ).isoformat(timespec="seconds"),
                    "fx_prefer": args.fx_source,
                    "rows": rows,
                },
                fh,
                ensure_ascii=False,
                indent=2,
            )
        print(f"\n[json] wrote {args.json}")

    # 纯 A 行本来就没有 H 腿，不算失败
    bad = [
        r for r in rows
        if r["hk_code"] and (r["hk_price"] is None or r["fx_hkd_cny"] is None)
    ]
    if bad:
        print(f"\n[exit 1] {len(bad)} 行缺数据: {[r['a_code'] for r in bad]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
