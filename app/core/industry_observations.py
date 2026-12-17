"""行业分类观测（CSMAR 协会口径 / baostock 延续口径）纯函数与 staging 导入辅助。

为什么新建
----------
2026-12-16 审计（`reports/211` §2.4、`reports/212` §5.1）确认：旧 `industry_history`
只收 `Indcd`（CSRC 2012），原始 `FI_T1.dta` 里 2023Q2–2025Q1 的 `Indcd1`（中国上市公司
协会口径）43,901 行 / 5,568 只从未入库。两套代码不是恒等映射，不能改名续接：
- 重叠 259,035 行中同码 250,626；异码 8,409；
- 异码里 8,373 行门类字母相同，仅 36 行 / 2 对（C37→H61、C39→I65）跨门类。
因此把协会口径作为独立 `taxonomy='capco_association'` 观测，并另存映射审计；本模块只做
**纯解析/归一/对账/通用 upsert**，不碰正式库、不改共享 schema。

时间轴语义（防未来函数）
------------------------
- `report_date` = CSMAR `Accper`，是报告期而非公告日/业务生效日（`industry_history.py:236-247`）。
- `available_at` 用**法定披露截止日**保守兜底：年报/一季报 → 次年 4 月 30 日；半年报 → 8 月 31 日；
  三季报 → 10 月 31 日。标 `availability_basis='statutory_report_deadline'`。不把 `report_date`
  当业务变更日。
- baostock 截面是厂商"as-of"快照，`available_at=as_of_date`，标 `vendor_snapshot_asof`；
  `update_date` 另存，不当公告日。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.industry_history import csrc_gate_name

__all__ = [
    "CAPCO_TAXONOMY_VERSION",
    "CSMAR_FI_T1_INDUSTRY_COLUMNS",
    "CSMAR_SOURCE",
    "INDUSTRY_OBSERVATION_COLUMNS",
    "INDUSTRY_OBSERVATION_DDL",
    "NEW_SCOPE_START",
    "TAXONOMY_CAPCO_ASSOCIATION",
    "TAXONOMY_CSRC_2012",
    "TAXONOMY_CSRC_CONTINUATION_BAOSTOCK",
    "availability_at",
    "iter_csmar_indcd1_chunks",
    "mapping_audit",
    "observations_frame",
    "parse_baostock_industry_rows",
    "parse_csmar_indcd1_rows",
    "read_observations",
    "reconcile_snapshot_against_csmar",
    "upsert_industry_observations",
]

TAXONOMY_CSRC_2012 = "csrc_2012"
TAXONOMY_CAPCO_ASSOCIATION = "capco_association"
TAXONOMY_CSRC_CONTINUATION_BAOSTOCK = "csrc_continuation_baostock"
CAPCO_TAXONOMY_VERSION = "capco_association_v1"
CSMAR_SOURCE = "csmar_fi_t1"
BAOSTOCK_SOURCE = "baostock"

#: 原始附件中需要读取的列（`FI_T1[DES][dta].txt:5-9` 给出字段语义）。
CSMAR_FI_T1_INDUSTRY_COLUMNS: tuple[str, ...] = (
    "Stkcd", "Accper", "Typrep", "Source", "Indcd", "Indnme", "Indcd1", "Indnme1",
)

#: 2023Q2（2023-06-30）起为纯协会口径；此前为证监会 2012 口径。
NEW_SCOPE_START = date(2023, 6, 30)

#: 观测表列（长表/宽表混合：同时保留 L1 门类与 L2 大类，一股票一报告期一行）。
INDUSTRY_OBSERVATION_COLUMNS: tuple[str, ...] = (
    "stock_code",
    "report_date",
    "taxonomy",
    "taxonomy_version",
    "level1_code",
    "level1_name",
    "level2_code",
    "level2_name",
    "legacy_indcd",
    "legacy_indcd_name",
    "legacy_same_code",
    "disclosure_source",
    "available_at",
    "availability_basis",
    "in_new_scope",
    "source",
)

#: 供未来 schema 评审使用的目标表 DDL（本任务不执行到正式库）。
INDUSTRY_OBSERVATION_DDL = """
CREATE TABLE IF NOT EXISTS industry_observation (
    stock_code       VARCHAR NOT NULL,
    report_date      DATE    NOT NULL,
    taxonomy         VARCHAR NOT NULL,
    taxonomy_version VARCHAR NOT NULL,
    level1_code      VARCHAR,
    level1_name      VARCHAR,
    level2_code      VARCHAR,
    level2_name      VARCHAR,
    legacy_indcd     VARCHAR,
    legacy_indcd_name VARCHAR,
    legacy_same_code BOOLEAN,
    disclosure_source VARCHAR,
    available_at     DATE,
    availability_basis VARCHAR,
    in_new_scope     BOOLEAN,
    source           VARCHAR,
    PRIMARY KEY (stock_code, report_date, taxonomy)
)
"""

_BAOSTOCK_INDUSTRY_RE = re.compile(r"^([A-Z]\d{2})(.*)$")
_NULL_TEXTS = {"", "none", "nan", "nat", "null"}


def _clean_text(value: Any) -> str | None:
    """把 NaN/None/'None' 等统一成 None，其余去空白。"""
    if value is None:
        return None
    if isinstance(value, float) and pd.isna(value):
        return None
    text = str(value).strip()
    if text.lower() in _NULL_TEXTS:
        return None
    return text or None


def _to_date(value: Any) -> date | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if text.lower() in _NULL_TEXTS:
        return None
    try:
        return datetime.fromisoformat(text[:19]).date()
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def _clean_stock_code(value: Any) -> str | None:
    text = _clean_text(value)
    if text is None:
        return None
    if "." in text:  # baostock: sh.600000 / sz.000001
        text = text.split(".", 1)[-1]
    return text.zfill(6)


def _disclosure_source(value: Any) -> str | None:
    """`Source`: 0=定期报告, 1=IPO公告（原始值为 float）。"""
    text = _clean_text(value)
    if text is None:
        return None
    if text in {"0", "0.0"}:
        return "periodic_report"
    if text in {"1", "1.0"}:
        return "ipo_announcement"
    return f"raw:{text}"


def availability_at(report_date: date) -> date:
    """报告期 → 保守可知日（法定披露截止日）。

    年报/一季报：次年 4 月 30 日；半年报：8 月 31 日；三季报：10 月 31 日。
    这是"最晚披露日"，不是实际公告日；用于回测时绝不早于真实披露。
    """
    if report_date.month == 3:  # 一季报
        return date(report_date.year, 4, 30)
    if report_date.month == 6:  # 半年报
        return date(report_date.year, 8, 31)
    if report_date.month == 9:  # 三季报
        return date(report_date.year, 10, 31)
    if report_date.month == 12:  # 年报（次年披露）
        return date(report_date.year + 1, 4, 30)
    raise ValueError(f"非法报告期月份: {report_date.isoformat()}（只支持 3/6/9/12 月末）")


def parse_csmar_indcd1_rows(
    frame: pd.DataFrame,
    counters: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """CSMAR `FI_T1` 块 → 协会口径观测行。

    - 只取 `Typrep='A'`（合并报表）；实测附件全为 A，但显式过滤防未来变化。
    - 只保留 `Indcd1` 非空行（空协会码不伪造）；`Indcd`/`Indnme` 一并留作映射审计。
    - 一股票一报告期一行；`Indcd1` 同时给出 L1 门类字母（名称走 `csrc_gate_name`）与 L2。
    """
    counts: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    for record in frame.to_dict("records"):
        counts["rows_read"] += 1
        typrep = _clean_text(record.get("Typrep"))
        if typrep is not None and typrep.upper() != "A":
            counts["skipped_non_consolidated"] += 1
            continue
        stock_code = _clean_stock_code(record.get("Stkcd"))
        report_date = _to_date(record.get("Accper"))
        indcd1 = _clean_text(record.get("Indcd1"))
        indnme1 = _clean_text(record.get("Indnme1"))
        if stock_code is None or report_date is None:
            counts["skipped_bad_identity"] += 1
            continue
        if report_date.month not in {3, 6, 9, 12}:
            counts["skipped_non_quarter_end"] += 1
            continue
        if indcd1 is None:
            counts["skipped_empty_indcd1"] += 1
            continue
        indcd = _clean_text(record.get("Indcd"))
        indnme = _clean_text(record.get("Indnme"))
        rows.append(
            {
                "stock_code": stock_code,
                "report_date": report_date,
                "taxonomy": TAXONOMY_CAPCO_ASSOCIATION,
                "taxonomy_version": CAPCO_TAXONOMY_VERSION,
                "level1_code": indcd1[0].upper(),
                "level1_name": csrc_gate_name(indcd1),
                "level2_code": indcd1,
                "level2_name": indnme1,
                "legacy_indcd": indcd,
                "legacy_indcd_name": indnme,
                "legacy_same_code": (indcd == indcd1) if indcd is not None else None,
                "disclosure_source": _disclosure_source(record.get("Source")),
                "available_at": availability_at(report_date),
                "availability_basis": "statutory_report_deadline",
                "in_new_scope": report_date >= NEW_SCOPE_START,
                "source": CSMAR_SOURCE,
            }
        )
        if report_date >= NEW_SCOPE_START:
            counts["in_new_scope_rows"] += 1
    counts["rows_emitted"] = len(rows)
    if counters is not None:
        counters.update(counts)
    return rows


def iter_csmar_indcd1_chunks(
    dta_path: Path | str,
    *,
    chunk_size: int = 50_000,
) -> Iterator[pd.DataFrame]:
    """按块读取 `FI_T1.dta`（列裁剪 + 不转 category），控制内存峰值。"""
    path = Path(dta_path)
    if not path.exists():
        raise FileNotFoundError(f"CSMAR 原始附件不存在: {path}")
    yield from pd.read_stata(
        path,
        columns=list(CSMAR_FI_T1_INDUSTRY_COLUMNS),
        chunksize=chunk_size,
        convert_categoricals=False,
    )


def observations_frame(rows: Sequence[dict[str, Any]]) -> pd.DataFrame:
    """观测 dict 列表 → 固定列顺序的 DataFrame（可直写 Parquet）。"""
    frame = pd.DataFrame(list(rows), columns=list(INDUSTRY_OBSERVATION_COLUMNS))
    for column in ("report_date", "available_at"):
        frame[column] = pd.to_datetime(frame[column])
    for column in ("legacy_same_code", "in_new_scope"):
        frame[column] = frame[column].astype("boolean")
    return frame


def read_observations(parquet_path: Path | str) -> pd.DataFrame:
    """读回 staging Parquet（缺文件时报错，不静默空）。"""
    path = Path(parquet_path)
    if not path.exists():
        raise FileNotFoundError(f"staging 文件不存在: {path}")
    return pd.read_parquet(path)


def mapping_audit(
    observations: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """归纳 `Indcd` vs `Indcd1` 映射审计。

    返回 `(pairs, summary)`：
    - `pairs`: 每个 `(legacy_indcd, capco_code)` 对的 rows/stocks/名称/首末期；
    - `summary`: 重叠行、同码/异码、同门类字母/跨门类、同名/异名、双向多映射。
    """
    pair_rows: Counter[tuple[str, str]] = Counter()
    pair_stocks: dict[tuple[str, str], set[str]] = defaultdict(set)
    pair_old_names: dict[tuple[str, str], set[str]] = defaultdict(set)
    pair_new_names: dict[tuple[str, str], set[str]] = defaultdict(set)
    pair_periods: dict[tuple[str, str], list[date]] = defaultdict(list)
    new_to_old: dict[str, set[str]] = defaultdict(set)
    old_to_new: dict[str, set[str]] = defaultdict(set)
    overlap_rows = equal_rows = 0
    diff_same_l1 = diff_diff_l1 = diff_same_name = diff_diff_name = 0
    for row in observations:
        old = row.get("legacy_indcd")
        new = row.get("level2_code")
        if not old or not new:
            continue
        overlap_rows += 1
        key = (old, new)
        pair_rows[key] += 1
        pair_stocks[key].add(row["stock_code"])
        pair_old_names[key].add(row.get("legacy_indcd_name") or "")
        pair_new_names[key].add(row.get("level2_name") or "")
        pair_periods[key].append(row["report_date"])
        new_to_old[new].add(old)
        old_to_new[old].add(new)
        if old == new:
            equal_rows += 1
            continue
        same_letter = old[0].upper() == new[0].upper()
        if same_letter:
            diff_same_l1 += 1
        else:
            diff_diff_l1 += 1
        if (row.get("legacy_indcd_name") or "") == (row.get("level2_name") or ""):
            diff_same_name += 1
        else:
            diff_diff_name += 1

    pairs: list[dict[str, Any]] = []
    for (old, new), count in sorted(pair_rows.items(), key=lambda item: (-item[1], item[0])):
        periods = pair_periods[(old, new)]
        pairs.append(
            {
                "legacy_indcd": old,
                "legacy_indcd_name": sorted(pair_old_names[(old, new)]),
                "capco_code": new,
                "capco_name": sorted(pair_new_names[(old, new)]),
                "same_code": old == new,
                "same_l1_letter": old[0].upper() == new[0].upper(),
                "same_name": sorted(pair_old_names[(old, new)]) == sorted(pair_new_names[(old, new)]),
                "rows": count,
                "stocks": len(pair_stocks[(old, new)]),
                "first_period": min(periods),
                "last_period": max(periods),
            }
        )
    diff_pairs = [p for p in pairs if not p["same_code"]]
    summary = {
        "overlap_rows": overlap_rows,
        "equal_code_rows": equal_rows,
        "different_code_rows": overlap_rows - equal_rows,
        "different_same_l1_letter_rows": diff_same_l1,
        "different_different_l1_letter_rows": diff_diff_l1,
        "different_same_name_rows": diff_same_name,
        "different_different_name_rows": diff_diff_name,
        "distinct_legacy_codes": len(old_to_new),
        "distinct_capco_codes": len(new_to_old),
        "mismatched_pair_groups": len(diff_pairs),
        "new_codes_mapping_to_multiple_old": {k: len(v) for k, v in new_to_old.items() if len(v) > 1},
        "old_codes_mapping_to_multiple_new": {k: len(v) for k, v in old_to_new.items() if len(v) > 1},
    }
    return pairs, summary


def parse_baostock_industry_rows(
    rows: Iterable[Sequence[Any]],
    *,
    as_of_date: date | str,
    counters: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """baostock `query_stock_industry` 行 → continuation 观测行。

    baostock 字段顺序：`updateDate, code, code_name, industry, industryClassification`；
    `industry` 形如 "J66货币金融服务"（空串表示无行业）。仅做归一，不把厂商口径
    冒充官方协会分类：`taxonomy='csrc_continuation_baostock'`。
    """
    as_of = _to_date(as_of_date)
    if as_of is None:
        raise ValueError(f"非法 as_of_date: {as_of_date!r}")
    counts: Counter[str] = Counter()
    out: list[dict[str, Any]] = []
    for raw in rows:
        counts["rows_read"] += 1
        update_text = _clean_text(raw[0] if len(raw) > 0 else None)
        stock_code = _clean_stock_code(raw[1] if len(raw) > 1 else None)
        name = _clean_text(raw[2] if len(raw) > 2 else None)
        industry_raw = _clean_text(raw[3] if len(raw) > 3 else None)
        classification = _clean_text(raw[4] if len(raw) > 4 else None)
        if stock_code is None:
            counts["skipped_bad_stock_code"] += 1
            continue
        if industry_raw is None:
            counts["skipped_empty_industry"] += 1
            continue
        match = _BAOSTOCK_INDUSTRY_RE.match(industry_raw)
        if match is None:
            counts["skipped_unparsed_industry"] += 1
            continue
        code = match.group(1)
        out.append(
            {
                "stock_code": stock_code,
                "as_of_date": as_of,
                "update_date": _to_date(update_text),
                "name": name,
                "industry_raw": industry_raw,
                "taxonomy": TAXONOMY_CSRC_CONTINUATION_BAOSTOCK,
                "taxonomy_version": "baostock_industry_asof_v1",
                "level1_code": code[0].upper(),
                "level1_name": csrc_gate_name(code),
                "level2_code": code,
                "level2_name": match.group(2).strip() or None,
                "classification": classification,
                "available_at": as_of,
                "availability_basis": "vendor_snapshot_asof",
                "source": BAOSTOCK_SOURCE,
            }
        )
    counts["rows_emitted"] = len(out)
    if counters is not None:
        counters.update(counts)
    return out


def reconcile_snapshot_against_csmar(
    baostock_rows: Sequence[dict[str, Any]],
    csmar_rows: Sequence[dict[str, Any]],
    *,
    taxonomy_baostock: str = TAXONOMY_CSRC_CONTINUATION_BAOSTOCK,
    taxonomy_csmar: str = TAXONOMY_CAPCO_ASSOCIATION,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """baostock 某日截面 vs CSMAR 2025Q1 `Indcd1` 对账，产出差异清单与汇总。

    - `same`：同码；`diff`：异码（须人工核验是真实重分类还是口径漂移）；
    - `bs_missing`：CSMAR 有、baostock 该日无行业；`csmar_only`：整体不在 baostock；
    - `baostock_only`：baostock 有行业但 CSMAR 2025Q1 无记录（多为新股）。
    """
    bs = {r["stock_code"]: r for r in baostock_rows if r.get("taxonomy") == taxonomy_baostock}
    cs = {r["stock_code"]: r for r in csmar_rows if r.get("taxonomy") == taxonomy_csmar}
    diffs: list[dict[str, Any]] = []
    for code in sorted(set(bs) | set(cs)):
        b = bs.get(code)
        c = cs.get(code)
        if b is None:
            status = "csmar_only"
        elif c is None:
            status = "baostock_only"
        elif b["level2_code"] == c["level2_code"]:
            status = "same"
        else:
            status = "diff"
        diffs.append(
            {
                "stock_code": code,
                "status": status,
                "csmar_code": c["level2_code"] if c else None,
                "csmar_name": c["level2_name"] if c else None,
                "baostock_code": b["level2_code"] if b else None,
                "baostock_name": b["level2_name"] if b else None,
                "baostock_industry_raw": b["industry_raw"] if b else None,
                "baostock_as_of_date": b["as_of_date"] if b else None,
            }
        )
    counts = Counter(row["status"] for row in diffs)
    summary = {
        "baostock_rows": len(bs),
        "csmar_rows": len(cs),
        "overlap": len(set(bs) & set(cs)),
        "same": counts.get("same", 0),
        "diff": counts.get("diff", 0),
        "csmar_only": counts.get("csmar_only", 0),
        "baostock_only": counts.get("baostock_only", 0),
    }
    return diffs, summary


def upsert_industry_observations(
    conn: Any,
    frame: pd.DataFrame,
    *,
    table: str = "industry_observation",
    create_table: bool = True,
) -> int:
    """通用 DuckDB upsert（幂等，PK=stock_code+report_date+taxonomy）。

    `conn` 可以是临时/隔离库连接；本函数不选库、不加锁、不碰正式库。正式导入
    需 schema 评审通过后由维护脚本调用。
    """
    if create_table:
        conn.execute(INDUSTRY_OBSERVATION_DDL)
    columns = ", ".join(INDUSTRY_OBSERVATION_COLUMNS)
    conn.register("_industry_observation_src", frame[list(INDUSTRY_OBSERVATION_COLUMNS)])
    conn.execute(
        f"INSERT OR REPLACE INTO {table} ({columns}) SELECT {columns} FROM _industry_observation_src"
    )
    conn.unregister("_industry_observation_src")
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
