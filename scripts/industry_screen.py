"""行业历史量化指标 + 行业筛选 CLI（D5/D7，研究用近似；非官方认证 PIT）。

定位
----
把 ``app/core/backtest/industry_panel.py::compute_industry_panel`` 按目标年 2018–2024
（as-of 2019-05-06 … 2025-05-06）逐期计算，汇总成一个可直接查询/筛选的多年度 artifact：
默认 mode A（逐期 as-of 动态行业成员、未认证近似，``--membership asof``），
默认 artifact ``.planning/2026-12-29-full-completion/industry/industry_history_asof.json``（25 指标扩展版；
旧 16 指标 D7 artifact 保留在 ``.planning/2026-12-28-backtest-next/industry/industry_history_asof.json``，可用 ``--artifact`` 读取）；
``--membership latest`` 为旧 mode L（latest-restated 描述性），未给 ``--output`` 时仍写旧路径
``.planning/2026-12-18-backtest-delivery/industry/industry_history.json``（查询端可用 ``--artifact`` 读）。
本脚本 **只读** artifact；``--build`` 也只读正式库/ staging，把结果写到 planning 文件，不写任何数据库。

用法::

    uv run --locked python scripts/industry_screen.py                     # 总览：年份 / 指标 ok 率 / 局限
    uv run --locked python scripts/industry_screen.py --year 2024         # 目标年 2024（as-of 2025-05-06）行业指标表
    uv run --locked python scripts/industry_screen.py --as-of 2025-05-06
    uv run --locked python scripts/industry_screen.py --metric roic_nopat_median --min 0.10
    uv run --locked python scripts/industry_screen.py --metric roic_nopat_median --min 0.10 --year 2024 --top 5
    uv run --locked python scripts/industry_screen.py --industry 制造业     # 某行业 2018–2024 多年历史
    uv run --locked python scripts/industry_screen.py --industry C --metric roic_nopat_median
    uv run --locked python scripts/industry_screen.py --year 2024 --json
    uv run --locked python scripts/industry_screen.py --list-metrics
    uv run --locked python scripts/industry_screen.py --list-years
    # 研究用重算（读 DB/staging → 写 planning artifact；不写 DB）：
    # 默认 --membership asof → mode A；--membership latest → 旧 mode L
    uv run --locked python scripts/industry_screen.py --build --source db --write-csv
    uv run --locked python scripts/industry_screen.py --build --membership latest --source db

口径摘要
--------
- 目标年 ``target_year`` = as-of 年份 - 1；``--year`` 指目标财年（2018–2024）。
- 25 个指标直接来自引擎 ``compute_industry_panel``（A/L 模式；旧 16 + 新 9，公式见 ``METRIC_CATALOG``），
  不另写第二套公式；P（认证候选）保持旧 16 指标输出不变。
- 行业分类（均为 ``certified=False``，非官方认证）：
  * target 2018–2023（as-of 2019–2024）：``csrc_2012``，L1；
  * target 2024（as-of 2025）：``capco_association``，L1（分类体系切换，跨年同比不严格）。
  * **A（默认，``--membership asof``）逐期 as-of 动态成员**：每只股票在每个 as_of 取
    ``available_at <= as_of 当日 15:00`` 的最新可得逐期标签（``allow_latest=False``；CSMAR Indcd，
    certified=False / pit_verified=False），不是 latest-restated 回填；未认证近似、非 PIT 认证、
    backtest_eligible=false、不可回测/alpha。动态 as-of 成员由该未认证近似覆盖（不再列未覆盖）；
    ``label_profile.selection`` 记录选择口径与实际 report_date/available_at 分布。
  * **L（``--membership latest``）是 latest-restated**：每只股票在每个 taxonomy 内取“全库最新”标签
    回填所有年份，不是逐期 as-of 历史成员（csrc 以 2023-03-31/2023-04-30 为主，已退市/历史公司保留
    最后可得标签；capco 以 2025-03-31/2025-04-30 为主）；动态历史行业分类在 L 中仍属已知未覆盖项。
- 财务：缺数保留 **null + null_reason**，不填 0。
  * A/L 均走 ``l_descriptive`` original-first guard（``allow_latest=True``；只保留 original/first_observed/
    explicit correction，排除未验证 restatement/later revision）；A 的 cutoff 仍生效（available_at <=
    as_of 15:00），L 无 cutoff（latest-restated）。
  * ROIC/capex/fcf 若用到 ``not_mapped`` 派生输入（interest_bearing_debt/capex），来自非 PIT 独立账本，
    A/L 描述性路径允许读取；A 的 derived 行同样过滤 available_at <= cutoff，artifact 中显著披露。
- 单位：ratio 是小数（0.10 == 10%）；x 是倍数；percentile 0–100；HHI 0–10000 点；count 为年数。
- hurdle 默认 0.10（文档“ROIC 大于 10% 占比”）；``roic_hurdle_share`` = 目标年 NOPAT ROIC > hurdle
  的成员占“有有效 ROIC 的成员”的比例（分母为 n_effective，不是 n_total；n_total 仅披露）。
- 新 9 指标（仅 A/L，研究用近似、非官方认证 PIT、不可回测）：5/10 年个股收益中位数与正收益比例（as-of
  成员，幸存者偏差；复用 interval_total_return）；PE/PB 10 年日频分位（窗口每日成员中位序列；可用日数
  <60→null）；10 年龙头稳定性 / 10 年利润波动（与 5y 共用参数化 helper）；TTM 归母净利润同比（Q1+FY−Q1
  对齐；季报复用 original-first 版本守卫）。
- 未覆盖（不造数）：新构建只保留全行业市场份额（CR/HHI 仅是上市公司披露营收代理，非全行业真实份额；
  免费官方仅有规上工业/普查年口径，不能构成 2018–2024 年度 19 个 CSRC L1 全行业分母）；旧 16 指标
  artifact 自带旧 not_covered 清单仍可读。逐期 as-of 动态行业成员在 L 中仍非 as-of（L 另披露），在 A 中
  由未认证近似覆盖。

信任契约（任何输出都带）
------------------------
研究用近似 · 非官方认证 PIT：行业分类按法定披露日/年报可见代理（未逐份官方认证），财务按原报原值
优先清洗；仅行业层面研究/筛选，不构成 alpha 或投资建议。
- 本 CLI 只接受 ``schema_version=industry_history_v1`` 且 trust 声明为 research_approximate、
  official_certified=false、pit_claimed=false、backtest_eligible=false、alpha_claimed=false 的
  artifact；任何“官方认证/PIT/可回测/alpha”声明或状态矛盾的 artifact 都被拒绝（exit 2）。
- 旧 ``real-industry-panel-L-capco-20250506-nonpitfix.json``（guard 前污染，ROIC/capex/fcf 全 null）
  不是本入口的输入；schema 不匹配会被明确拒绝。新 artifact 必须由 guard 后重新计算。

退出码：0 = 成功（含合法的空筛选结果，明确提示无匹配且不填 0）；2 = 参数/artifact/信任边界错误。
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import os
import statistics
import sys
import time
import unicodedata
from collections import Counter
from contextlib import suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHEMA_VERSION = "industry_history_v1"
QUERY_SCHEMA_VERSION = "industry_screen_query_v1"

DEFAULT_ARTIFACT = ROOT / ".planning/2026-12-29-full-completion/industry/industry_history_asof.json"
L_ARTIFACT = ROOT / ".planning/2026-12-18-backtest-delivery/industry/industry_history.json"
MEMBERSHIPS = ("asof", "latest")
ASOF_ARTIFACT = DEFAULT_ARTIFACT
DEFAULT_STAGING = (
    ROOT
    / ".planning/2026-12-17-backtest-completion"
    / "backtest-staging-supplemented-baostock-actions-sina6-terminals"
)
L_DEFINITION_TEMPLATE = ROOT / "app/resources/backtest/L_latest_restated_descriptive_only_20250506.json"
DEFAULT_TARGET_YEARS = tuple(range(2018, 2025))
DEFAULT_AS_OF_MONTH_DAY = (5, 6)

TRUST_BANNER = (
    "研究用近似 · 非官方认证 PIT：行业分类按法定披露日/年报可见代理（未逐份官方认证），"
    "财务按原报原值优先清洗；仅行业层面研究/筛选，不构成 alpha 或投资建议"
)
TRUST_LEVEL = "research_approximate"
TRUST_FALSE_KEYS = (
    "official_certified", "pit_claimed", "backtest_eligible", "alpha_claimed", "investment_advice",
)
TRUST_BANNER_KEYWORDS = ("研究用近似", "非官方认证", "不构成 alpha")

MODE_DESCRIPTIONS = {
    "A": "A as-of 未认证近似（逐期 as-of 动态行业成员；非 PIT 认证；不可回测）",
    "L": "L latest-restated（最新标签回填；非 PIT；不可回测）",
}

OLD_POLLUTED_ARTIFACT_NOTE = (
    "旧 real-industry-panel-L-capco-20250506-nonpitfix.json 是 guard 前污染 artifact（ROIC/capex/fcf 全 null），"
    "不得直接用于筛选/回测；本 artifact 由 guard 后重新计算，未复用旧数值。"
)

#: 25 指标目录（与 industry_panel.INDUSTRY_METRIC_NAMES 同序；前 16 为旧核心指标，
#: 后 9 为 2026-12-29 新增的长周期/日频估值/TTM 指标；label/short 仅展示用）。
METRIC_CATALOG: dict[str, dict[str, str]] = {
    "roic_nopat_median": {
        "label": "行业 ROIC(NOPAT) 中位数",
        "short": "ROIC中位",
        "unit": "ratio",
        "dimension": "1_盈利与分布",
        "direction": "higher_better",
        "formula": "目标年各成员 roic_nopat 的中位数；roic_nopat = NOPAT / 投入资本（引擎唯一公式）",
    },
    "roic_nopat_median_5y": {
        "label": "行业 ROIC(NOPAT) 中位数（5 年）",
        "short": "ROIC中位5y",
        "unit": "ratio",
        "dimension": "1_盈利与分布",
        "direction": "higher_better",
        "formula": "5 年窗口内每年先取成员 ROIC 中位数，再取这 5 个年度中位数的中位数；缺任一年→null missing_periods",
    },
    "roic_operating_median_5y": {
        "label": "行业 ROIC(经营利润) 中位数（5 年）",
        "short": "经营ROIC5y",
        "unit": "ratio",
        "dimension": "1_盈利与分布",
        "direction": "higher_better",
        "formula": "同上，但用 roic_operating（经营利润口径）；作为 NOPAT 口径的稳健性对照",
    },
    "roic_hurdle_share": {
        "label": "ROIC 超过 hurdle 的成员占比",
        "short": "ROIC>阈值占比",
        "unit": "ratio",
        "dimension": "1_盈利与分布",
        "direction": "higher_better",
        "formula": "目标年有效 roic_nopat 成员中 > hurdle（默认 0.10，after_tax）的比例；分母=n_effective，非全体成员",
    },
    "profit_growth_volatility": {
        "label": "行业总利润增长率波动率",
        "short": "利润增长波动",
        "unit": "ratio",
        "dimension": "1_盈利与分布",
        "direction": "lower_better",
        "formula": "各年可得成员净利润求和→行业总利润；相邻年增长率（上年≤0 视为失效基数→null nonpositive_profit_base）的标准差(ddof=1)",
    },
    "profit_loss_year_count": {
        "label": "行业总利润为负的年数（5 年）",
        "short": "亏损年数",
        "unit": "count",
        "dimension": "1_盈利与分布",
        "direction": "lower_better",
        "formula": "5 年窗口内行业总利润（可得成员求和）< 0 的年份数；n_total=5",
    },
    "cr3": {
        "label": "CR3（上市公司披露营收代理）",
        "short": "CR3",
        "unit": "ratio",
        "dimension": "2_竞争格局",
        "direction": "neutral",
        "formula": "目标年成员披露营业收入占本行业样本合计的前 3 名份额；不是全行业市场份额；营收样本 <3→null",
    },
    "cr5": {
        "label": "CR5（上市公司披露营收代理）",
        "short": "CR5",
        "unit": "ratio",
        "dimension": "2_竞争格局",
        "direction": "neutral",
        "formula": "同上，前 5 名份额；样本 <5→null",
    },
    "hhi": {
        "label": "HHI（上市公司披露营收代理）",
        "short": "HHI",
        "unit": "index_points_0_10000",
        "dimension": "2_竞争格局",
        "direction": "neutral",
        "formula": "各成员营收份额（%）平方和；0–10000 点；非全行业份额",
    },
    "leader_top3_stability": {
        "label": "龙头前 3 座次稳定性（5 年前→目标年）",
        "short": "龙头前3稳定",
        "unit": "ratio",
        "dimension": "2_竞争格局",
        "direction": "higher_better",
        "formula": "目标年前 3 与 5 年前前 3 名单（同一 as-of 成员口径）交集数 / 3；任一端不足 3 家→null",
    },
    "capex_to_ocf": {
        "label": "资本开支 / 经营现金流（行业合计）",
        "short": "CapEx/OCF",
        "unit": "ratio",
        "dimension": "3_现金流",
        "direction": "lower_better",
        "formula": "目标年成员 capex 合计 / ocf 合计；ocf 合计≤0→null INVALID_DENOMINATOR（不截断）",
    },
    "fcf_to_net_profit": {
        "label": "自由现金流 / 净利润（行业合计）",
        "short": "FCF/净利",
        "unit": "ratio",
        "dimension": "3_现金流",
        "direction": "higher_better",
        "formula": "目标年成员 fcf（net_profit 口径，引擎 fcf 字段）合计 / net_profit 合计；净利润合计≤0→null INVALID_DENOMINATOR",
    },
    "pe_median": {
        "label": "行业 PE 中位数（as-of 收盘）",
        "short": "PE中位",
        "unit": "x",
        "dimension": "4_估值",
        "direction": "neutral",
        "formula": "as-of 价格日原始收盘×最新总股本 / 目标年归母净利润；仅净利润>0 入样；中位数",
    },
    "pb_median": {
        "label": "行业 PB 中位数（as-of 收盘）",
        "short": "PB中位",
        "unit": "x",
        "dimension": "4_估值",
        "direction": "neutral",
        "formula": "as-of 价格日原始收盘×最新总股本 / 目标年归母权益；仅权益>0 入样；中位数",
    },
    "pe_percentile": {
        "label": "行业 PE 历史分位（5 个年末点，0–100）",
        "short": "PE分位",
        "unit": "percentile_0_100",
        "dimension": "4_估值",
        "direction": "neutral",
        "formula": "当前 pe_median 在 5 个年末点行业 PE 中位数序列中的百分位（≤当前值的点数/总点数×100）；点<3→null",
    },
    "pb_percentile": {
        "label": "行业 PB 历史分位（5 个年末点，0–100）",
        "short": "PB分位",
        "unit": "percentile_0_100",
        "dimension": "4_估值",
        "direction": "neutral",
        "formula": "同上，PB 序列；历史点用各年末原始收盘×最新总股本 / 该年可见原报归母权益；点<3→null",
    },
    "industry_stock_long_run_return_median_5y": {
        "label": "行业内个股长期收益率中位数（5 年）",
        "short": "个股5y收益中位",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "higher_better",
        "formula": (
            "as-of 行业成员（该行成员）自 as_of−5 年同月日（非交易日取其后首个交易日）开盘买入持有到 "
            "as_of 价日收盘的累计总回报（含现金分红/送转/配股 lapse/退市结算；复用 "
            "interval_total_return rights=decline, bridge_to_next_tradable_bar, "
            "bridge_suspended_day_events=True），在 PROVABLE 成员上的中位数；起点日未上市"
            "（listing_date>起点日）/非 PROVABLE/无价不入样；n_effective=0→null。成员为 as-of "
            "成员（幸存者偏差：窗口内已退市/已移出者不在内）"
        ),
    },
    "industry_stock_long_run_return_median_10y": {
        "label": "行业内个股长期收益率中位数（10 年）",
        "short": "个股10y收益中位",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "higher_better",
        "formula": "同上 N=10；加载窗起点晚于 as_of−10 年锚点→null history_before_loaded_window（不造数）",
    },
    "industry_stock_positive_return_share_5y": {
        "label": "行业内个股正收益比例（5 年）",
        "short": "个股5y正收益占比",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "higher_better",
        "formula": "上述 5 年 PROVABLE 成员中 gross_return>0 的比例（分母=n_effective）；0 有效→null；成员为 as-of 成员（幸存者偏差）",
    },
    "industry_stock_positive_return_share_10y": {
        "label": "行业内个股正收益比例（10 年）",
        "short": "个股10y正收益占比",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "higher_better",
        "formula": "同上 N=10；加载窗不足起点→null history_before_loaded_window",
    },
    "pe_10y_daily_percentile": {
        "label": "行业 PE 10 年日频历史分位（0–100）",
        "short": "PE10y日频分位",
        "unit": "percentile_0_100",
        "dimension": "5_长周期结果与对齐",
        "direction": "neutral",
        "formula": (
            "窗口（as_of−10 年锚点首个交易日至 as_of 价日）每个交易日：收盘×当日在册总股本"
            "（day 15:00；A allow_latest=False / L allow_latest=True）÷ 当日可见的最近一年年报归母"
            "净利润（pnp>0 才入样；年报 l_descriptive original-first，A cutoff / L 最新；最新财年"
            "不可见/无年报回退前 1–3 财年；最新可见年报 pnp<=0 该日不入样），逐成员 PE 取日频中位；"
            "百分位=≤as_of 当日日频中位值的日数/可用日数×100（与日频序列同口径，不用旧 pe_median）；"
            "可用日数<60→null insufficient_daily_history；加载窗不足→history_before_loaded_window"
        ),
    },
    "pb_10y_daily_percentile": {
        "label": "行业 PB 10 年日频历史分位（0–100）",
        "short": "PB10y日频分位",
        "unit": "percentile_0_100",
        "dimension": "5_长周期结果与对齐",
        "direction": "neutral",
        "formula": (
            "同上 PB：归母权益>0 才入样；按当日可见的最近一年年报归母权益；逐成员 PB 取日频中位；"
            "百分位=≤as_of 当日日频中位值的日数/可用日数×100"
        ),
    },
    "leader_10y_stability": {
        "label": "龙头前 3 座次稳定性（10 年前→目标年）",
        "short": "龙头前3稳定10y",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "neutral",
        "formula": (
            "目标年营收前 3 与 target_year−10 营收前 3 名单（同一 as-of 成员口径）交集数/3；"
            "任一端不足 3 家正营收→null；与 leader_top3_stability 共用参数化 helper（不复制公式）"
        ),
    },
    "profit_volatility_10y": {
        "label": "10 年利润增长率波动率（9 个相邻年增长率）",
        "short": "利润增长波动10y",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "lower_better",
        "formula": (
            "窗口 target_year−9..target_year（9 个相邻年增长率，base year=target_year−9）；各年可得"
            "成员净利润求和→行业总利润；相邻年增长率（上一年≤0 不入样并置 null "
            "nonpositive_profit_base）的标准差(ddof=1)；缺年→null missing_profit_years；与 5y 指标"
            "共用参数化 helper"
        ),
    },
    "ttm_parent_np_yoy_median": {
        "label": "TTM 归母净利润同比中位数（Q1+FY−Q1 对齐）",
        "short": "TTM归母同比中位",
        "unit": "ratio",
        "dimension": "5_长周期结果与对齐",
        "direction": "higher_better",
        "formula": (
            "as-of 成员：TTM(as_of)=Q1(as_of年)+FY(目标年)−Q1(目标年)；TTM(一年前)=Q1(目标年)+"
            "FY(目标年−1)−Q1(目标年−1)；两值都可得且 TTM_prev>0→YoY=TTM/TTM_prev−1；中位数；任一"
            "所需季报/年报缺失→n_missing_quarter 不入样；季报版本守卫复用 annual_l_latest_allowed"
            "（pit_candidate_usable + first_disclosure_status/revision_kind original-first）；"
            "A cutoff=as_of 15:00 / L 无 cutoff 取最新可得"
        ),
    },
}
METRIC_NAMES: tuple[str, ...] = tuple(METRIC_CATALOG)
LEGACY_METRIC_NAMES: tuple[str, ...] = METRIC_NAMES[:16]
_ALLOWED_UNITS = ("ratio", "x", "percentile_0_100", "index_points_0_10000", "count")

DIMENSION_BLOCKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("维度1 · 盈利能力与分布（ratio=小数，0.10=10%；count=年数）",
     ("roic_nopat_median", "roic_nopat_median_5y", "roic_operating_median_5y",
      "roic_hurdle_share", "profit_growth_volatility", "profit_loss_year_count")),
    ("维度2 · 竞争格局（上市公司披露营收代理，非全行业份额）",
     ("cr3", "cr5", "hhi", "leader_top3_stability")),
    ("维度3 · 现金流与资本消耗（行业合计比率）",
     ("capex_to_ocf", "fcf_to_net_profit")),
    ("维度4 · 估值与历史分位（x=倍；percentile 0–100；5 个年末点）",
     ("pe_median", "pb_median", "pe_percentile", "pb_percentile")),
    ("维度5 · 长周期结果与对齐（5/10 年日频/9 个增长率/TTM；仅 A/L，P 保持旧 16 指标）",
     ("industry_stock_long_run_return_median_5y", "industry_stock_long_run_return_median_10y",
      "industry_stock_positive_return_share_5y", "industry_stock_positive_return_share_10y",
      "pe_10y_daily_percentile", "pb_10y_daily_percentile", "leader_10y_stability",
      "profit_volatility_10y", "ttm_parent_np_yoy_median")),
)

UNIT_NOTES = {
    "ratio": "ratio=小数（0.10=10%）",
    "x": "x=倍",
    "percentile_0_100": "percentile=0–100",
    "index_points_0_10000": "HHI 点=0–10000",
    "count": "count=年数",
}
DIRECTION_NOTES = {
    "higher_better": "越高越好",
    "lower_better": "越低越好",
    "neutral": "中性（仅描述/排序不表示优劣）",
}

#: 新构建（A 与 L）仅保留这一项未覆盖；旧 16 指标 artifact 自带旧清单，读端按 artifact 原样展示。
NOT_COVERED: tuple[dict[str, str], ...] = (
    {
        "metric": "whole_industry_market_share",
        "label": "全行业市场份额",
        "reason": (
            "不可得（免费官方仅有：《中国统计年鉴》2018–2024 按行业「规模以上工业企业」营业收入，"
            "口径 ≥2000万元、仅采矿业/制造业/电力热力燃气及水生产和供应业 3/19 个 CSRC L1、"
            "GB/T 4754 分类、JPG 源；《中国经济普查年鉴》2018/2023「全部工业企业」或部分行业企业"
            "法人仅普查年、不含个体户/行政事业、GB/T 分类——不能构成 2018–2024 年度 19 个 CSRC L1 "
            "全行业分母）。CR3/CR5/HHI 仅上市公司披露营收代理，不是全行业真实份额。"
        ),
    },
)
LEGACY_NOT_COVERED_METRICS: tuple[str, ...] = (
    "industry_stock_long_run_return_median_5y", "industry_stock_long_run_return_median_10y",
    "industry_stock_positive_return_share", "pe_pb_10y_daily_percentile",
    "leader_10y_stability", "profit_volatility_10y", "dynamic_asof_industry_membership",
    "whole_industry_market_share", "ttm_alignment",
)
WHOLE_INDUSTRY_MARKET_SHARE_REASON: str = NOT_COVERED[0]["reason"]

TAXONOMY_SWITCH_NOTE = (
    "target 2018–2023 (as_of 2019–2024) 使用 csrc_2012（L1）；target 2024 (as_of 2025-05-06) "
    "切换为 capco_association（L1）。两套分类口径不同，跨年数值/行业数不可严格同比。"
    "L 为 latest-restated（每只股票在该 taxonomy 取全库最新标签，不随 as_of 变化）：csrc 各年以 "
    "report_date 2023-03-31 / available_at 2023-04-30 标签为主，但 2023 目标年另含 79 只 2022-12-31、"
    "2018 目标年另含 104 只更早标签（已退市/历史公司保留最后可得标签，2018–2022 各季日期）；"
    "capco 以 2025-03-31 / 2025-04-30 为主（另 8 只 2024-09-30）。非逐期 as-of 历史成员；"
    "各年成员集合随 as-of 上市存续不同。实际分布见各年 label_profile。"
)

LATEST_LABEL_TAXONOMY_NOTE = (
    "L 模式取该 taxonomy 内每只股票的全库最新标签回填（latest-restated），不随 as_of 变化；"
    "同一 taxonomy 内每只股票各年使用同一标签，但各年成员集合随 as-of 上市存续不同。"
    "不是逐期 as-of 历史成员；非 PIT、非官方认证。实际选中标签的 report_date/available_at 分布见 "
    "label_profile（csrc 以 2023-03-31/2023-04-30 为主，已退市/历史公司保留最后可得标签；"
    "capco 以 2025-03-31/2025-04-30 为主）。"
)

ASOF_TAXONOMY_SWITCH_NOTE = (
    "target 2018–2023 (as_of 2019–2024) 使用 csrc_2012（L1）；target 2024 (as_of 2025-05-06) "
    "切换为 capco_association（L1）。两套分类口径不同，跨年数值/行业数不可严格同比。"
    "A 为逐期 as-of 动态成员（每只股票在每个 as-of 取 available_at <= as_of 当日 15:00 的最新可得"
    "逐期标签，certified=False、pit_verified=False、allow_latest=False）：CSMAR Indcd 季末标签的 "
    "available_at 为法定披露截止/年报可见代理，不同年份可能选中不同标签/不同行业；不是每 taxonomy "
    "最新标签回填。仍非官方认证 PIT、不可回测；实际分布见各年 label_profile。"
)

ASOF_LABEL_TAXONOMY_NOTE = (
    "A 模式逐期 as-of 动态成员：对每个 as-of 上市股票取 available_at <= as_of 当日 15:00 的"
    "最新可得逐期行业标签（CSMAR Indcd 季末标签；certified=False、pit_verified=False；allow_latest=False）；"
    "不同年份可用不同标签（动态 as-of 成员），不是每 taxonomy 最新标签回填。available_at 为法定披露截止/"
    "年报可见代理，标签可能滞后/回填；非官方认证 PIT，不可回测、不可作 alpha。"
    "实际选中标签的 report_date/available_at 分布见各年 label_profile。"
)

LIMITATIONS: tuple[str, ...] = (
    "研究用近似 / 非官方认证 PIT：所有行业标签 certified=False，available_at 依据法定披露日或年报可见代理；"
    "未逐份官方认证，不称“可信 PIT 行业面板”，不称“行业 ROIC 认证”。",
    "L 模式 = latest-restated 描述性（audit.pit_only=false、latest_restated_used=true、backtest_eligible=false）；"
    "只能用于行业层面研究/筛选，不得进入 A/B 回测、不得作 alpha/投资建议。",
    "行业分类为最新标签回填（L latest-restated，非逐期 as-of 历史成员）：每只股票在每个 taxonomy 内各年使用同一个"
    "全库最新标签（不随 as-of 变化），实际选中的 report_date/available_at 分布见各年 label_profile。"
    "csrc_2012 年份以 2023-03-31（available_at 2023-04-30）为主；2023 目标年另含 79 只 report_date=2022-12-31；"
    "已退市/历史公司保留其最后可得标签（2018 年有 104 只更早日期，2018–2022 各季）。capco_association（2024 目标年）"
    "以 2025-03-31（available_at 2025-04-30）为主，另 8 只 2024-09-30。各年成员集合因 as-of 上市存续不同而不同；"
    "2023 目标年用 csrc 时标签主要为 2023-04-30 可见的 2022 年报口径，存在分类时滞。",
    "taxonomy 在 as-of 2025（target 2024）从 csrc_2012 切到 capco_association；两套分类口径不同，2024 与 "
    "2018–2023 的行业数值/行业数不可严格同比，跨年比较需谨慎。",
    "财务为 original-first 清洗（annual_l_latest_allowed：只保留 original/first_observed/explicit correction，"
    "排除未验证 restatement/later revision/later_observed）；因此部分公司/年份缺值→null+reason（尤其银行等金融业 "
    "缺经营利润/税/有息负债/资本开支），不补 0、不用 suspect 值。",
    "ROIC 有效覆盖有限：“ok” 只表示该行业至少有有效 ROIC 观测。目标年 roic_nopat_median 的 n_effective 占映射成员"
    "比例：2018 19.9%、2019 17.3%、2020 14.6%、2021 18.3%、2022 22.9%、2023 27.1%、2024 29.3%"
    "（723/3626 … 1515/5173）；5 年 ROIC 的股票-年有效率约 15–21%。roic_hurdle_share 分母为“有有效 ROIC 的成员”"
    "（n_effective）而非全体成员；银行/金融及缺 operating_profit/税/有息负债/capex 等字段的成员未入样。"
    "不得把 ROIC 中位/门槛占比当全行业或全成员口径；n_effective 与 n_total 在每格披露。",
    "目标年财务有效覆盖（n_financial_valid/n_stocks）：2018 51.0%、2019 49.9%、2020 64.7%、2021 72.4%、"
    "2022 77.5%、2023 80.6%、2024 81.6%；价格/股本覆盖 92.7%→98.5%。早期年份（尤其 2018–2019）大量成员缺目标年"
    "年度期末观测（缺数→null，不补 0），相关 n_effective 偏低；与 staging 财务原报/可清洗观测在 2015–2019 段覆盖"
    "不足有关，不是指标公式失败。",
    "行业未知/未映射：as-of 上市但无该 taxonomy 标签的成员数 2020 42、2021 80、2022 184、2023 241、2024 241"
    "（2018/2019 为 0）；这些成员不进入任何行业行（n_universe_listed_asof 与 n_stocks_mapped 差额即 unknown），"
    "仅在各年 warnings 记 industry_unknown；不伪造归属。",
    "ROIC/capex/fcf 可能用到非 PIT 的 not_mapped 派生账本（interest_bearing_debt/capex，仅 L 允许读取；"
    "见 non_pit_latest_only_derived_inputs / ledger sha256）；不是官方报表科目映射，不能当 PIT 认证值。",
    "5 年指标严格：5 年 ROIC 需窗口内每年都有有效观测，缺年→null+missing_periods；利润波动/亏损年数仍为 5 年"
    "窗口（行业总利润=可得成员净利润求和，覆盖不全时按可得样本）；10 年利润波动为独立指标 profit_volatility_10y"
    "（窗口 target−9..target，9 个相邻年增长率，base year=target−9），两者共用同一参数化 helper。",
    "集中度 CR3/CR5/HHI 是上市公司披露营收的行业内份额代理，不是全行业市场份额；leader_top3_stability 为 "
    "as-of 成员口径下目标年 vs 5 年前前 3 名单重合度；leader_10y_stability 为 vs 10 年前前 3（同一 as-of 成员"
    "口径，共用参数化 helper；任一端不足 3 家正营收→null）。",
    "估值是近似：PE/PB 中位（pe_median/pb_median）用 as-of 价格日原始收盘×最新总股本 / 目标年归母净利润或"
    "归母权益（L 取最新股本，不是历史时点股本；总股本为全库最新值）；pe_percentile/pb_percentile 仍为 5 个"
    "年末点历史分位（各年 raw close×最新总股本 / 该年可见原报，点<3→null；负利润/负权益不入样）。"
    "pe_10y_daily_percentile/pb_10y_daily_percentile 为 10 年日频分位：窗口（as_of−10 年锚点首个交易日至 "
    "as_of 价日）每个交易日各成员 PE/PB=收盘×当日 15:00 在册总股本/当日可见最近一年年报归母净利润或归母权益"
    "（pnp>0/权益>0 才入样；年报 l_descriptive original-first，L 无 cutoff 取该财年最新可得；最新财年不可见/无"
    "年报可回退前 1–3 财年；最新可见年报 pnp/权益≤0 或缺失时该日不入样、不再回退更老正值年），逐成员取日频中位；"
    "当前值为 as_of 当日日频中位值（与日频序列同口径，不用旧 pe_median/pb_median），百分位=≤当前值的日数/"
    "可用日数×100；可用日数<60→null insufficient_daily_history；加载窗不足→null history_before_loaded_window。"
    "仍研究用近似、非官方认证 PIT、不可回测；未做季报/TTM 估值（TTM 仅用于 ttm_parent_np_yoy_median 利润同比）。",
    "ROIC hurdle 默认 0.10（after_tax NOPAT 口径）；roic_hurdle_share 分母为“有有效 ROIC 的成员”，n_total 仅披露。"
    "可用 --build --hurdle 调整；旧样例定义曾用 0.08，本 artifact 按文档“ROIC>10%”用 0.10。",
    "长周期指标披露（5/10 年个股收益与正收益比例）：基于 as-of 成员（幸存者偏差：窗口内已退市/已移出者不在"
    "样本内）；持有期为 as_of−N 年同月日（非交易日取其后首个交易日）开盘买入→as_of 价日收盘；复用 "
    "interval_total_return(rights=decline, bridge_to_next_tradable_bar, bridge_suspended_day_events=True) "
    "与 D4 同一实现；起点日未上市/非 PROVABLE（退市结算缺失、公司行动不完整等）/无价不入样，n_effective=0→null；"
    "details 披露 n_effective/n_total/各排除数/起止日；10y 需加载窗覆盖 as_of−10 年锚点（build 默认 date_from="
    "min_as_of−10*366−30 天；显式 --date-from 太晚→null history_before_loaded_window，不造数）。",
    "TTM 对齐披露：ttm_parent_np_yoy_median 只用累计季报 Q1 + 年报 FY；固定 as_of=目标年+1 的 5-06，最新累计"
    "季报为 as_of 年 Q1（03-31）；TTM(as_of)=Q1(as_of年)+FY(目标年)−Q1(目标年)，TTM(一年前)=Q1(目标年)+"
    "FY(目标年−1)−Q1(目标年−1)，TTM_prev>0 才入样；缺任一季报/年报→成员不入样（details n_missing_quarter）；"
    "季报版本守卫复用 annual_l_latest_allowed（original-first 单一谓词；另要求 pit_candidate_usable；"
    "first_disclosure_status/revision_kind 口径见 details）；季报覆盖 2013 起，早期数据不足时成员不入样；"
    "L 为同报告期无 cutoff 取最新版，仍非 PIT。",
    f"全行业市场份额仍不覆盖（A/L 新构建仅保留此项）：{WHOLE_INDUSTRY_MARKET_SHARE_REASON}",
    "已实现项不再列未覆盖：5/10 年个股收益中位数与正收益比例、PE/PB 10 年日频分位、10 年龙头稳定性、"
    "10 年利润波动、TTM 对齐均为研究用近似新指标（查看 artifact.metrics_catalog 与 details）；旧 16 指标 "
    "artifact 保留自身旧 not_covered 清单原样。L 仍为 latest-restated 标签回填（非逐期 as-of 历史成员），"
    "仍非官方认证 PIT、不可回测、不构成 alpha/投资建议。",
)

ASOF_LIMITATIONS: tuple[str, ...] = (
    "研究用近似 / 非官方认证 PIT：所有行业标签 certified=False、pit_verified=False（certified=0 / pit_verified=0）；available_at 依据"
    "法定披露日/年报可见代理；未逐份官方认证，不称“可信 PIT 行业面板”，不称“行业 ROIC 认证”。",
    "A 模式 = as-of 未认证近似（audit.pit_only=false、latest_restated_used=false、backtest_eligible=false）；"
    "行业成员按 as-of 时点从 available_at <= cutoff 的逐期标签动态选择，但不是认证 PIT；只能用于行业层面"
    "研究/筛选，不得进入回测、不得作 alpha/投资建议。",
    "行业成员为逐期 as-of 动态选择（A）：每只股票在每个 as-of 取 available_at <= as_of 当日 15:00 的"
    "最新可得标签（allow_latest=False）；CSMAR Indcd 季末标签的 available_at 为法定披露截止/年报可见代理，"
    "历史标签可能滞后、被后续期次回填订正或与当时实际分类不一致（uncertified），不是当时真实行业归属的"
    "认证记录。实际选中的 report_date/available_at 分布见各年 label_profile；各年成员集合随 as-of 上市存续"
    "与可用标签不同而不同。",
    "taxonomy 在 as-of 2025（target 2024）从 csrc_2012 切到 capco_association；两套分类口径不同，2024 与 "
    "2018–2023 的行业数值/行业数不可严格同比，跨年比较需谨慎。",
    "财务为 l_descriptive original-first 清洗 + cutoff（allow_latest=True 仅启用原报/首次/显式更正清洗，"
    "所有观测含 not_mapped 派生账本仍过滤 available_at <= as_of 15:00）：只保留 original/first_observed/"
    "explicit correction，排除未验证 restatement/later revision/later observed；缺数→null+reason（尤其银行"
    "等金融业缺经营利润/税/有息负债/资本开支），不补 0、不用 suspect 值。",
    "ROIC 有效覆盖有限：“ok” 只表示该行业至少有有效 ROIC 观测。roic_nopat_median 的 n_effective/n_total、"
    "n_financial_valid/n_stocks 与价格/股本覆盖以 artifact 各年 coverage、metric_summary 与每格 n_effective 为准"
    "（逐期成员变化后与 L 对照不同，不手抄固定数字）；roic_hurdle_share 分母为“有有效 ROIC 的成员”"
    "（n_effective）而非全体成员；银行/金融及缺 operating_profit/税/有息负债/capex 等字段的成员未入样。"
    "不得把 ROIC 中位/门槛占比当全行业或全成员口径；n_effective 与 n_total 在每格披露。",
    "目标年财务有效覆盖（n_financial_valid/n_stocks）与价格/股本覆盖逐年披露于 artifact.coverage；早期年份"
    "（尤其 2018–2019）大量成员缺目标年年度期末观测（缺数→null，不补 0），相关 n_effective 偏低；"
    "与 staging 财务原报/可清洗观测在 2015–2019 段覆盖不足有关，不是指标公式失败。",
    "行业未知/未映射：as-of 上市但无可用（available_at <= cutoff）逐期标签的成员数逐年披露于 "
    "year.n_industry_unknown（n_universe_listed_asof 与 n_stocks_mapped 差额即 unknown），并在各年 warnings "
    "记 industry_unknown；这些成员不进入任何行业行，不伪造归属。",
    "ROIC/capex/fcf 可能用到非 PIT 的 not_mapped 派生账本（interest_bearing_debt/capex；A 描述性路径允许"
    "读取，但 derived 行同样过滤 available_at <= as_of 15:00；见 non_pit_latest_only_derived_inputs / ledger "
    "sha256）；不是官方报表科目映射，不能当 PIT 认证值。",
    "5 年指标严格：5 年 ROIC 需窗口内每年都有有效观测，缺年→null+missing_periods；利润波动/亏损年数仍为 5 年"
    "窗口（行业总利润=可得成员净利润求和，覆盖不全时按可得样本）；10 年利润波动为独立指标 profit_volatility_10y"
    "（窗口 target−9..target，9 个相邻年增长率，base year=target−9），两者共用同一参数化 helper。",
    "集中度 CR3/CR5/HHI 是上市公司披露营收的行业内份额代理，不是全行业市场份额；leader_top3_stability 为 "
    "as-of 成员口径下目标年 vs 5 年前前 3 名单重合度；leader_10y_stability 为 vs 10 年前前 3（同一 as-of 成员"
    "口径，共用参数化 helper；任一端不足 3 家正营收→null）。",
    "估值是近似：PE/PB 中位（pe_median/pb_median）用 as-of 价格日原始收盘×as-of 总股本 / 目标年归母净利润或"
    "归母权益（A 取 as-of 股本，不是全库最新值）；pe_percentile/pb_percentile 仍为 5 个年末点历史分位"
    "（各年末 15:00 cutoff 可见财报×年末股本，点<3→null；负利润/负权益不入样）。"
    "pe_10y_daily_percentile/pb_10y_daily_percentile 为 10 年日频分位：窗口（as_of−10 年锚点首个交易日至 "
    "as_of 价日）每个交易日各成员 PE/PB=收盘×当日 15:00 在册总股本（A total_shares_at(day 15:00, "
    "allow_latest=False)）/当日可见最近一年年报归母净利润或归母权益（pnp>0/权益>0 才入样；年报 l_descriptive "
    "original-first + cutoff；最新财年尚未可见/无年报可回退前 1–3 财年；最新可见年报 pnp/权益≤0 或缺失时该日"
    "不入样、不再回退更老正值年），逐成员取日频中位；当前值为 as_of 当日日频中位值（与日频序列同口径，不用旧 "
    "pe_median/pb_median），百分位=≤当前值的日数/可用日数×100；可用日数<60→null insufficient_daily_history；"
    "加载窗不足→null history_before_loaded_window。仍研究用近似、非官方认证 PIT、不可回测；未做季报/TTM 估值"
    "（TTM 仅用于 ttm_parent_np_yoy_median 利润同比）。",
    "ROIC hurdle 默认 0.10（after_tax NOPAT 口径）；roic_hurdle_share 分母为“有有效 ROIC 的成员”，n_total 仅披露。"
    "可用 --build --hurdle 调整；本 artifact 按文档“ROIC>10%”用 0.10。",
    "长周期指标披露（5/10 年个股收益与正收益比例）：基于 as-of 成员（幸存者偏差：窗口内已退市/已移出者不在"
    "样本内）；持有期为 as_of−N 年同月日（非交易日取其后首个交易日）开盘买入→as_of 价日收盘；复用 "
    "interval_total_return(rights=decline, bridge_to_next_tradable_bar, bridge_suspended_day_events=True) "
    "与 D4 同一实现；起点日未上市/非 PROVABLE（退市结算缺失、公司行动不完整等）/无价不入样，n_effective=0→null；"
    "details 披露 n_effective/n_total/各排除数/起止日；10y 需加载窗覆盖 as_of−10 年锚点（build 默认 date_from="
    "min_as_of−10*366−30 天；显式 --date-from 太晚→null history_before_loaded_window，不造数）。",
    "TTM 对齐披露：ttm_parent_np_yoy_median 只用累计季报 Q1 + 年报 FY；固定 as_of=目标年+1 的 5-06，最新累计"
    "季报为 as_of 年 Q1（03-31）；TTM(as_of)=Q1(as_of年)+FY(目标年)−Q1(目标年)，TTM(一年前)=Q1(目标年)+"
    "FY(目标年−1)−Q1(目标年−1)，TTM_prev>0 才入样；缺任一季报/年报→成员不入样（details n_missing_quarter）；"
    "季报版本守卫复用 annual_l_latest_allowed（original-first 单一谓词；另要求 pit_candidate_usable；"
    "first_disclosure_status/revision_kind 口径见 details）；季报覆盖 2013 起，早期数据不足时成员不入样；"
    "A 按 cutoff=as_of 15:00 可见，口径见 details，仍非 PIT。",
    f"全行业市场份额仍不覆盖（A/L 新构建仅保留此项）：{WHOLE_INDUSTRY_MARKET_SHARE_REASON}",
    "已实现项不再列未覆盖：5/10 年个股收益中位数与正收益比例、PE/PB 10 年日频分位、10 年龙头稳定性、"
    "10 年利润波动、TTM 对齐均为研究用近似新指标（查看 artifact.metrics_catalog 与 details）；旧 16 指标 "
    "artifact 保留自身旧 not_covered/limitations 原样。逐期 as-of 动态行业成员已由 A 的未认证近似覆盖"
    "（不再列为未覆盖），但非认证 PIT、不可回测；均不构成 alpha/投资建议。",
)


class ScreenError(Exception):
    """用户可见的参数/artifact/信任边界错误（exit 2）。"""


class ArtifactError(ScreenError):
    """artifact 缺失/损坏/schema 或信任契约不符。"""


# ── 小工具 ────────────────────────────────────────────────────────────────


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _default_trust() -> dict[str, Any]:
    return {
        "level": TRUST_LEVEL,
        "banner": TRUST_BANNER,
        "official_certified": False,
        "pit_claimed": False,
        "backtest_eligible": False,
        "alpha_claimed": False,
        "investment_advice": False,
    }


def _default_db_path() -> Path:
    """正式 DuckDB 路径：当前工作树或任一祖先目录下的 data/valuedashboard.duckdb。"""
    for base in (ROOT, *ROOT.parents):
        candidate = base / "data" / "valuedashboard.duckdb"
        if candidate.is_file():
            return candidate
    return ROOT.parents[2] / "data" / "valuedashboard.duckdb"


def _taxonomy_for_as_of(as_of: date) -> str:
    """as-of 2019–2024 → csrc_2012；as-of 2025 → capco_association（taxonomy 切换如实披露）。"""
    return "csrc_2012" if as_of.year <= 2024 else "capco_association"


def _as_of_for_target_year(target_year: int) -> date:
    return date(target_year + 1, DEFAULT_AS_OF_MONTH_DAY[0], DEFAULT_AS_OF_MONTH_DAY[1])


def _default_date_from(min_as_of: date, lookback_years: int = 5) -> str:
    """build 默认价格加载起点：min(as_of) − max(lookback_years,10)*366 − 30 天（10y 指标需回溯 10 年）。"""
    return (min_as_of - timedelta(days=max(int(lookback_years), 10) * 366 + 30)).isoformat()


def _panel_mode_for_membership(membership: str) -> str:
    """asof → A（逐期 as-of 未认证近似）；latest → L（旧 latest-restated 描述性）。"""
    return "A" if membership == "asof" else "L"


def _default_artifact_for(membership: str) -> Path:
    """A 新默认路径；L 旧路径保留（旧 artifact 仍可 --artifact 读取）。"""
    return ASOF_ARTIFACT if membership == "asof" else L_ARTIFACT


def _validate_membership(membership: Any) -> str:
    if membership not in MEMBERSHIPS:
        raise ScreenError(
            f"--membership 非法: {membership!r}（只支持 asof|latest；asof=A 未认证近似，latest=L 旧 latest-restated）"
        )
    return str(membership)


def _mode_description(mode: Any) -> str:
    return MODE_DESCRIPTIONS.get(str(mode), f"{mode}（未知模式）")


def _artifact_mode(artifact: dict[str, Any]) -> str:
    modes = {str(year.get("mode")) for year in artifact.get("years", {}).values()}
    if len(modes) == 1:
        return next(iter(modes))
    return "mixed"


def _not_covered_for_membership(membership: str) -> list[dict[str, str]]:
    """A/L 新构建（25 指标）只剩全行业市场份额未覆盖；旧 16 指标 artifact 自带旧清单（读取时原样展示）。"""
    _validate_membership(membership)
    return [dict(item) for item in NOT_COVERED]


def _limitations_for_membership(membership: str) -> list[str]:
    return list(ASOF_LIMITATIONS if _panel_mode_for_membership(membership) == "A" else LIMITATIONS)


def _read_json_file(path: Path, what: str) -> Any:
    if not path.is_file():
        raise ScreenError(f"{what}不存在: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScreenError(f"{what}读取失败（JSON 无效或不可读）: {path}: {exc}") from exc


# ── artifact schema / 信任边界校验 ────────────────────────────────────────


def _validate_trust(trust: Any, where: str) -> None:
    if not isinstance(trust, dict):
        raise ArtifactError(f"{where}.trust 缺失或不是对象；只接受研究用近似 artifact")
    if trust.get("level") != TRUST_LEVEL:
        raise ArtifactError(
            f"{where}.trust.level={trust.get('level')!r} 不是 {TRUST_LEVEL!r}；"
            "本入口只接受研究用近似（非官方认证/非 PIT）artifact"
        )
    for key in TRUST_FALSE_KEYS:
        if trust.get(key) is not False:
            raise ArtifactError(
                f"{where}.trust.{key}={trust.get(key)!r}：artifact 声称官方认证/PIT/可回测/alpha/投资建议，"
                "本 CLI 拒绝展示（只接受研究用近似）。"
            )
    banner = trust.get("banner")
    if not isinstance(banner, str) or not banner.strip():
        raise ArtifactError(f"{where}.trust.banner 缺失")
    missing = [kw for kw in TRUST_BANNER_KEYWORDS if kw not in banner]
    if missing:
        raise ArtifactError(
            f"{where}.trust.banner 缺少诚实边界关键词 {missing}；不是有效的信任横幅: {banner!r}"
        )


_FALSE_CLAIM_KEYS = (
    "pit_certified", "pit_verified", "official_certified", "pit_claimed",
    "alpha_claimed", "investment_advice",
)


def _validate_false_claims(container: Any, where: str) -> None:
    """任何位置出现的认证/PIT/alpha 声明都必须是 false（A 尤其不得冒充认证 PIT）。"""
    if not isinstance(container, dict):
        return
    for key in _FALSE_CLAIM_KEYS:
        if key in container and container.get(key) is not False:
            raise ArtifactError(
                f"{where}.{key}={container.get(key)!r}：只接受研究用近似（非官方认证/非 PIT/非 alpha/"
                "非投资建议）artifact，拒绝官方认证/PIT/alpha/投资建议声明。"
            )


def _validate_cell(metric: str, cell: Any, unit: str, where: str) -> None:
    if not isinstance(cell, dict):
        raise ArtifactError(f"{where}.metrics.{metric} 不是对象")
    if "value" not in cell:
        raise ArtifactError(f"{where}.metrics.{metric} 缺字段 value")
    for key in ("unit", "n_effective", "n_total", "null_reason", "status"):
        if key not in cell:
            raise ArtifactError(f"{where}.metrics.{metric} 缺字段 {key}")
    if cell.get("unit") != unit:
        raise ArtifactError(
            f"{where}.metrics.{metric}.unit={cell.get('unit')!r} 与 metrics_catalog={unit!r} 不一致"
        )
    value = cell.get("value")
    if value is not None and not _is_number(value):
        raise ArtifactError(f"{where}.metrics.{metric}.value={value!r} 不是有限数值")
    ne, nt = cell.get("n_effective"), cell.get("n_total")
    if not (isinstance(ne, int) and not isinstance(ne, bool) and ne >= 0):
        raise ArtifactError(f"{where}.metrics.{metric}.n_effective={ne!r} 非法（需非负整数）")
    if not (isinstance(nt, int) and not isinstance(nt, bool) and nt >= 0):
        raise ArtifactError(f"{where}.metrics.{metric}.n_total={nt!r} 非法（需非负整数）")
    status = cell.get("status")
    reason = cell.get("null_reason")
    if value is None:
        if status == "ok":
            raise ArtifactError(f"{where}.metrics.{metric} value=null 却 status='ok'（状态矛盾）")
        if not isinstance(reason, str) or not reason.strip():
            raise ArtifactError(f"{where}.metrics.{metric} value=null 但缺 null_reason（不允许空原因/填 0）")
    else:
        if status != "ok":
            raise ArtifactError(f"{where}.metrics.{metric} value={value} 却 status={status!r}")
        if reason not in (None, ""):
            raise ArtifactError(f"{where}.metrics.{metric} 有值却带 null_reason={reason!r}")


def validate_artifact(artifact: Any) -> dict[str, Any]:
    """校验 artifact schema + 信任契约；返回原对象（失败抛 ArtifactError）。"""
    if not isinstance(artifact, dict):
        raise ArtifactError("artifact 顶层不是 JSON 对象")
    version = artifact.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ArtifactError(
            f"不支持的 artifact schema_version={version!r}；本 CLI 只接受 {SCHEMA_VERSION} 多年度历史 artifact。"
            "旧单年 real-industry-panel-*.json（含 guard 前污染版 nonpitfix）不是本入口输入，不得直接使用；"
            "请先 --build 重新计算。"
        )
    _validate_trust(artifact.get("trust"), "artifact")
    if not isinstance(artifact.get("artifact_id"), str) or not artifact["artifact_id"]:
        raise ArtifactError("artifact.artifact_id 缺失")
    _validate_false_claims(artifact, "artifact")
    scope = artifact.get("scope")
    if not isinstance(scope, dict):
        raise ArtifactError("artifact.scope 缺失或不是对象")
    scope_mode = scope.get("mode")
    if scope_mode not in ("L", "A"):
        raise ArtifactError(
            f"artifact.scope.mode={scope_mode!r}；只接受 L（latest-restated 描述性）或 "
            "A（as-of 未认证近似）"
        )
    if scope.get("backtest_eligible") is not None and scope.get("backtest_eligible") is not False:
        raise ArtifactError("artifact.scope.backtest_eligible 不是 false；研究用近似 artifact 不可回测")
    _validate_false_claims(scope, "artifact.scope")
    catalog = artifact.get("metrics_catalog")
    if not isinstance(catalog, dict) or not catalog:
        raise ArtifactError("artifact.metrics_catalog 缺失或为空")
    for name, meta in catalog.items():
        if not isinstance(meta, dict):
            raise ArtifactError(f"metrics_catalog.{name} 不是对象")
        for key in ("label", "unit", "dimension", "direction"):
            if not isinstance(meta.get(key), str) or not meta[key]:
                raise ArtifactError(f"metrics_catalog.{name}.{key} 缺失")
        if meta["unit"] not in _ALLOWED_UNITS:
            raise ArtifactError(f"metrics_catalog.{name}.unit={meta['unit']!r} 非法")
        if meta["direction"] not in DIRECTION_NOTES:
            raise ArtifactError(f"metrics_catalog.{name}.direction={meta['direction']!r} 非法")
    missing_legacy = [m for m in LEGACY_METRIC_NAMES if m not in catalog]
    if missing_legacy:
        raise ArtifactError(f"metrics_catalog 缺少引擎核心 16 指标: {missing_legacy}")
    # 新构建（metric_count == len(catalog)）要求行/格覆盖 artifact 自带 catalog 的每个指标；
    # 旧 16 指标 artifact 仍按自带 catalog 校验（16==16），不强制新 9 项。
    declared_count = scope.get("metric_count")
    if declared_count is not None and declared_count != len(catalog):
        raise ArtifactError(
            f"artifact.scope.metric_count={declared_count!r} 与 metrics_catalog 指标数 "
            f"{len(catalog)} 不一致"
        )
    if declared_count is not None and declared_count == len(catalog):
        required_metrics = list(catalog)
    else:
        required_metrics = [m for m in LEGACY_METRIC_NAMES if m in catalog]
    years = artifact.get("years")
    if not isinstance(years, dict) or not years:
        raise ArtifactError("artifact.years 缺失或为空")
    for year_key, year_obj in years.items():
        try:
            target = int(year_key)
        except (TypeError, ValueError) as exc:
            raise ArtifactError(f"years 的键 {year_key!r} 不是年份") from exc
        where = f"years['{year_key}']"
        if str(target) != str(year_key):
            raise ArtifactError(f"{where}: 键应为规范年份字符串")
        if not isinstance(year_obj, dict):
            raise ArtifactError(f"{where} 不是对象")
        if year_obj.get("target_year") != target:
            raise ArtifactError(f"{where}.target_year={year_obj.get('target_year')!r} 与键不一致")
        as_of_text = year_obj.get("as_of")
        try:
            as_of_day = date.fromisoformat(str(as_of_text))
        except (TypeError, ValueError) as exc:
            raise ArtifactError(f"{where}.as_of={as_of_text!r} 不是 ISO 日期") from exc
        if target != as_of_day.year - 1:
            raise ArtifactError(f"{where}: target_year({target}) 应等于 as_of({as_of_text}) 年份-1")
        year_mode = year_obj.get("mode")
        if year_mode not in ("L", "A"):
            raise ArtifactError(
                f"{where}.mode={year_mode!r}；只接受 L（latest-restated 描述性）或 A（as-of 未认证近似）"
            )
        if year_mode != scope_mode:
            raise ArtifactError(
                f"{where}.mode={year_mode!r} 与 artifact.scope.mode={scope_mode!r} 不一致"
                "（同一 artifact 的年份必须是同一模式）"
            )
        if year_obj.get("backtest_eligible") is not False:
            raise ArtifactError(f"{where}.backtest_eligible 不是 false；研究用近似 artifact 不可回测")
        _validate_false_claims(year_obj, where)
        if year_obj.get("taxonomy") not in ("csrc_2012", "capco_association"):
            raise ArtifactError(f"{where}.taxonomy={year_obj.get('taxonomy')!r} 非法")
        rows = year_obj.get("industries")
        if not isinstance(rows, list) or not rows:
            raise ArtifactError(f"{where}.industries 缺失或为空（不允许无行业行的伪面板）")
        seen_codes: set[str] = set()
        for idx, row in enumerate(rows):
            rwhere = f"{where}.industries[{idx}]"
            if not isinstance(row, dict):
                raise ArtifactError(f"{rwhere} 不是对象")
            code = row.get("industry_code")
            if not isinstance(code, str) or not code.strip():
                raise ArtifactError(f"{rwhere}.industry_code 缺失")
            if code in seen_codes:
                raise ArtifactError(f"{rwhere}.industry_code={code!r} 重复")
            seen_codes.add(code)
            if not isinstance(row.get("industry_name"), str) or not row["industry_name"].strip():
                raise ArtifactError(f"{rwhere}.industry_name 缺失")
            if not isinstance(row.get("metrics"), dict):
                raise ArtifactError(f"{rwhere}.metrics 缺失")
            for metric in required_metrics:
                if metric not in row["metrics"]:
                    raise ArtifactError(f"{rwhere}.metrics 缺少 {metric}")
                _validate_cell(metric, row["metrics"][metric], catalog[metric]["unit"], rwhere)
            row_mode = row.get("mode")
            if row_mode not in (None, "L", "A"):
                raise ArtifactError(f"{rwhere}.mode={row_mode!r} 非 L/A")
            if row_mode is not None and row_mode != year_mode:
                raise ArtifactError(
                    f"{rwhere}.mode={row_mode!r} 与 {where}.mode={year_mode!r} 不一致"
                )
            if row.get("backtest_eligible") not in (None, False):
                raise ArtifactError(f"{rwhere}.backtest_eligible 非 false")
            _validate_false_claims(row, rwhere)
    return artifact


def load_artifact(path: str | Path) -> dict[str, Any]:
    target = Path(path).expanduser()
    artifact = _read_json_file(target, "artifact ")
    return validate_artifact(artifact)


# ── 展示小工具 ────────────────────────────────────────────────────────────


def _dw(text: Any) -> int:
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text)
    )


def _pad(text: Any, width: int, align: str = "left") -> str:
    s = str(text)
    gap = width - _dw(s)
    if gap <= 0:
        return s
    return (" " * gap + s) if align == "right" else (s + " " * gap)


def _render_table(
    headers: list[str], rows: list[list[Any]], aligns: list[str] | None = None
) -> list[str]:
    """纯文本表格（CJK 宽度对齐；不做截断）。"""
    if aligns is None:
        aligns = ["left"] * len(headers)
    normalized = [
        [str(c).replace("\n", " ") if c is not None else "" for c in row] for row in rows
    ]
    widths = [_dw(h) for h in headers]
    for row in normalized:
        if len(row) != len(headers):
            raise ValueError("table row width mismatch")
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _dw(cell))
    lines = [
        " | ".join(_pad(headers[i], widths[i], aligns[i]) for i in range(len(headers))).rstrip(),
        "-+-".join("-" * widths[i] for i in range(len(headers))),
    ]
    for row in normalized:
        lines.append(
            " | ".join(_pad(row[i], widths[i], aligns[i]) for i in range(len(headers))).rstrip()
        )
    return lines


def _fmt_value(value: Any, unit: str) -> str:
    if value is None:
        return "null"
    if not _is_number(value):
        return str(value)
    v = float(value)
    if unit == "ratio":
        return f"{v:.4f}"
    if unit == "x":
        return f"{v:.2f}"
    if unit == "percentile_0_100":
        return f"{v:.1f}"
    if unit == "index_points_0_10000":
        return f"{v:.0f}"
    if unit == "count":
        return f"{v:.0f}" if abs(v - round(v)) < 1e-9 else f"{v:.2f}"
    return f"{v:.4f}"


def _fmt_cell(cell: dict[str, Any]) -> str:
    return _fmt_value(cell.get("value"), str(cell.get("unit") or ""))


def _banner_lines() -> list[str]:
    sep = "=" * 100
    return [
        sep,
        f"【信任横幅】{TRUST_BANNER}",
        "信任边界：official_certified=false · pit_claimed=false · backtest_eligible=false · "
        "alpha_claimed=false · investment_advice=false（研究用近似，非 PIT，非投资建议）",
        "单位：ratio 为小数（0.10 = 10%）；x 为倍；percentile 0–100；HHI 0–10000 点；count 为年数。"
        "缺数一律 null+原因，不填 0。",
        f"注意：{OLD_POLLUTED_ARTIFACT_NOTE}",
        sep,
    ]


# ── 查询实现 ──────────────────────────────────────────────────────────────


def _artifact_meta(artifact: dict[str, Any], path: str | Path) -> dict[str, Any]:
    return {
        "path": str(Path(path).expanduser().resolve()),
        "schema_version": artifact.get("schema_version"),
        "artifact_id": artifact.get("artifact_id"),
        "generated_at": artifact.get("generated_at"),
        "csv": artifact.get("csv"),
    }


def _sorted_year_keys(artifact: dict[str, Any]) -> list[str]:
    return sorted(artifact["years"], key=int)


def _year_numeric_list(artifact: dict[str, Any]) -> list[int]:
    return [int(k) for k in _sorted_year_keys(artifact)]


def _require_metric(artifact: dict[str, Any], metric: str | None) -> dict[str, Any] | None:
    if metric is None:
        return None
    if metric not in artifact["metrics_catalog"]:
        raise ScreenError(
            f"未知指标 {metric!r}；可用指标（{len(artifact['metrics_catalog'])} 个，"
            f"以 artifact 自带 catalog 为准）: {', '.join(artifact['metrics_catalog'])}"
        )
    return artifact["metrics_catalog"][metric]


def _resolve_year(
    artifact: dict[str, Any], year: str | None, as_of: str | None
) -> str | None:
    years = _sorted_year_keys(artifact)
    valid_years = ", ".join(years)
    target: int | None = None
    if year is not None:
        text = str(year).strip()
        if not text.isdigit():
            raise ScreenError(f"--year 非法: {year!r}（需整数目标财年）；可用目标年: {valid_years}")
        target = int(text)
        if str(target) not in artifact["years"]:
            raise ScreenError(
                f"--year {target} 不在 artifact 中；可用目标年（target_year）: {valid_years}。"
                "提示：--year 是目标财年，as-of = 目标年+1 的 5 月 6 日（例：--year 2024 对应 --as-of 2025-05-06）。"
            )
    if as_of is not None:
        text = str(as_of).strip()
        matches = [k for k in years if artifact["years"][k].get("as_of") == text]
        if not matches:
            options = ", ".join(f"{k}→{artifact['years'][k].get('as_of')}" for k in years)
            raise ScreenError(f"--as-of {text!r} 不在 artifact 中；可选 as-of（目标年→as-of）: {options}")
        matched_key = matches[0]
        if target is not None and str(target) != matched_key:
            raise ScreenError(
                f"--year {target} 与 --as-of {text} 不一致：as-of {text} 对应 target_year={matched_key}"
            )
        return matched_key
    return str(target) if target is not None else None


def _resolve_industry(artifact: dict[str, Any], query: str) -> str:
    raw = str(query).strip()
    if not raw:
        raise ScreenError("--industry 不能为空；请给行业代码（如 C）或名称（如 制造业）")
    names: dict[str, set[str]] = {}
    for key in _sorted_year_keys(artifact):
        for row in artifact["years"][key]["industries"]:
            names.setdefault(row["industry_code"], set()).add(row["industry_name"])
    codes_sorted = sorted(names)
    if raw.upper() in names:
        return raw.upper()
    exact = [c for c in codes_sorted if raw in names[c]]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ScreenError(
            f"--industry {raw!r} 匹配多个行业（名称相同/重复）: "
            + "; ".join(f"{c}={sorted(names[c])}" for c in exact)
            + "；请改用行业代码。"
        )
    sub = [c for c in codes_sorted if any(raw in n for n in names[c])]
    if len(sub) == 1:
        return sub[0]
    if len(sub) > 1:
        raise ScreenError(
            f"--industry {raw!r} 匹配多个行业: "
            + "; ".join(f"{c}={sorted(names[c])}" for c in sub)
            + "；请用完整名称或行业代码。"
        )
    listing = "; ".join(f"{c}={sorted(names[c])[0]}" for c in codes_sorted)
    raise ScreenError(f"未知行业 {raw!r}；可用行业（代码=名称）: {listing}")


def _compute_metric_summary(
    rows: list[dict[str, Any]], catalog: dict[str, Any]
) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for metric in catalog:
        values: list[float] = []
        ok = 0
        null_reasons: Counter[str] = Counter()
        ne_sum = 0
        nt_sum = 0
        for row in rows:
            cell = row["metrics"][metric]
            ne_sum += int(cell.get("n_effective") or 0)
            nt_sum += int(cell.get("n_total") or 0)
            value = cell.get("value")
            if value is None:
                null_reasons[str(cell.get("null_reason") or "uncomputable")] += 1
            else:
                ok += 1
                values.append(float(value))
        summary[metric] = {
            "cells": len(rows),
            "ok": ok,
            "null": len(rows) - ok,
            "null_reasons": dict(sorted(null_reasons.items())),
            "n_effective_sum": ne_sum,
            "n_total_sum": nt_sum,
            "value_min": round(min(values), 8) if values else None,
            "value_median": round(float(statistics.median(values)), 8) if values else None,
            "value_max": round(max(values), 8) if values else None,
        }
    return summary


def _compute_coverage(
    artifact: dict[str, Any], catalog: dict[str, Any]
) -> dict[str, Any]:
    years = artifact["years"]
    total_cells = 0
    ok_cells = 0
    by_metric: dict[str, Any] = {}
    metric_acc: dict[str, dict[str, Any]] = {
        m: {"cells": 0, "ok": 0, "null_reasons": Counter()} for m in catalog
    }
    by_year: dict[str, Any] = {}
    for year_key in _sorted_year_keys(artifact):
        rows = years[year_key]["industries"]
        y_cells = 0
        y_ok = 0
        for row in rows:
            for metric in catalog:
                cell = row["metrics"][metric]
                metric_acc[metric]["cells"] += 1
                y_cells += 1
                total_cells += 1
                if cell.get("value") is None:
                    metric_acc[metric]["null_reasons"][
                        str(cell.get("null_reason") or "uncomputable")
                    ] += 1
                else:
                    metric_acc[metric]["ok"] += 1
                    y_ok += 1
                    ok_cells += 1
        by_year[year_key] = {
            "n_industries": len(rows),
            "cells": y_cells,
            "ok": y_ok,
            "null": y_cells - y_ok,
            "ok_rate": round(y_ok / y_cells, 4) if y_cells else None,
        }
    for metric, acc in metric_acc.items():
        by_metric[metric] = {
            "cells": acc["cells"],
            "ok": acc["ok"],
            "null": acc["cells"] - acc["ok"],
            "ok_rate": round(acc["ok"] / acc["cells"], 4) if acc["cells"] else None,
            "null_reasons": dict(sorted(acc["null_reasons"].items())),
        }
    return {
        "target_years": _year_numeric_list(artifact),
        "n_year_industries": total_cells // len(catalog) if catalog else 0,
        "n_cells": total_cells,
        "cells_ok": ok_cells,
        "cells_null": total_cells - ok_cells,
        "cells_ok_rate": round(ok_cells / total_cells, 4) if total_cells else None,
        "by_metric": by_metric,
        "by_year": by_year,
    }


def _coverage_summary(year_obj: dict[str, Any]) -> dict[str, Any]:
    rows = year_obj["industries"]
    n_stocks = sum(int(r.get("n_stocks") or 0) for r in rows)
    n_fin = sum(int(r.get("n_financial_valid") or 0) for r in rows)
    n_price = sum(int(r.get("n_price_valid") or 0) for r in rows)
    total_cells = sum(len(r["metrics"]) for r in rows)
    ok_cells = sum(
        1 for r in rows for c in r["metrics"].values() if c.get("value") is not None
    )
    src: Counter[str] = Counter()
    for r in rows:
        for k, v in (r.get("annual_metric_value_source_counts") or {}).items():
            src[str(k)] += int(v)
    return {
        "n_industries": len(rows),
        "n_stocks_sum": n_stocks,
        "n_financial_valid_sum": n_fin,
        "n_price_valid_sum": n_price,
        "n_universe_listed_asof": int(year_obj.get("n_universe_listed_asof") or 0),
        "n_industry_unknown": int(year_obj.get("n_industry_unknown") or 0),
        "annual_report_coverage_weighted": round(n_fin / n_stocks, 4) if n_stocks else None,
        "price_and_shares_coverage_weighted": round(n_price / n_stocks, 4) if n_stocks else None,
        "cells": total_cells,
        "ok_cells": ok_cells,
        "ok_rate": round(ok_cells / total_cells, 4) if total_cells else None,
        "annual_metric_value_source_counts_total": dict(sorted(src.items())),
    }


def _collect_metric_entries(
    artifact: dict[str, Any],
    metric: str,
    *,
    year_key: str | None = None,
    industry_code: str | None = None,
) -> list[dict[str, Any]]:
    year_keys = [year_key] if year_key is not None else _sorted_year_keys(artifact)
    entries: list[dict[str, Any]] = []
    for yk in year_keys:
        year_obj = artifact["years"][yk]
        for row in year_obj["industries"]:
            if industry_code is not None and row["industry_code"] != industry_code:
                continue
            cell = row["metrics"][metric]
            entries.append({
                "year": int(yk),
                "target_year": int(yk),
                "as_of": year_obj.get("as_of"),
                "taxonomy": year_obj.get("taxonomy"),
                "code": row["industry_code"],
                "industry_code": row["industry_code"],
                "industry_name": row["industry_name"],
                "name": row["industry_name"],
                "value": cell.get("value"),
                "unit": cell.get("unit"),
                "n_effective": cell.get("n_effective"),
                "n_total": cell.get("n_total"),
                "null_reason": cell.get("null_reason"),
                "status": cell.get("status"),
            })
    return entries


def _order_flag(meta: dict[str, Any], ascending: bool) -> bool:
    """返回 True = 数值从高到低（否则从低到高）；null 永远排最后。

    默认按指标方向取“好在前”：higher_better 高→低、lower_better 低→高、neutral 高→低；
    ``--ascending`` 表示反向（取 bottom）：higher_better 低→高、lower_better 高→低、neutral 低→高。
    """
    default_desc = meta.get("direction") != "lower_better"
    if ascending:
        return not default_desc
    return default_desc


def _split_sorted(
    entries: list[dict[str, Any]], descending: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    values = [e for e in entries if e["value"] is not None]
    nulls = [e for e in entries if e["value"] is None]
    values.sort(key=lambda e: (int(e["year"]), str(e["code"])))
    values.sort(key=lambda e: float(e["value"]), reverse=descending)
    nulls.sort(key=lambda e: (int(e["year"]), str(e["code"])))
    return values, nulls


def _threshold_filter(
    entries: list[dict[str, Any]], min_value: float | None, max_value: float | None
) -> tuple[list[dict[str, Any]], int]:
    """按阈值过滤（null 不参与、不计为 0）；返回 (matched_with_value, n_null_excluded)。"""
    applied = min_value is not None or max_value is not None
    matched: list[dict[str, Any]] = []
    null_count = 0
    for e in entries:
        value = e["value"]
        if value is None:
            if applied:
                null_count += 1
            continue
        if min_value is not None and float(value) < min_value:
            continue
        if max_value is not None and float(value) > max_value:
            continue
        matched.append(e)
    return matched, null_count


def query_overview(artifact: dict[str, Any], artifact_path: str | Path) -> dict[str, Any]:
    coverage = artifact.get("coverage")
    if not isinstance(coverage, dict) or "by_metric" not in coverage:
        coverage = _compute_coverage(artifact, artifact["metrics_catalog"])
    years_table: list[dict[str, Any]] = []
    for yk in _sorted_year_keys(artifact):
        yobj = artifact["years"][yk]
        cov = _coverage_summary(yobj)
        years_table.append({
            "year": int(yk),
            "target_year": int(yk),
            "as_of": yobj.get("as_of"),
            "taxonomy": yobj.get("taxonomy"),
            "mode": yobj.get("mode"),
            "verdict": yobj.get("verdict"),
            "reason_codes": yobj.get("reason_codes"),
            "run_id": yobj.get("run_id"),
            "n_industries": len(yobj["industries"]),
            "n_universe_listed_asof": cov["n_universe_listed_asof"],
            "n_industry_unknown": cov["n_industry_unknown"],
            "n_stocks_sum": cov["n_stocks_sum"],
            "n_financial_valid_sum": cov["n_financial_valid_sum"],
            "n_price_valid_sum": cov["n_price_valid_sum"],
            "cells": cov["cells"],
            "ok_cells": cov["ok_cells"],
            "ok_rate": cov["ok_rate"],
        })
    return {
        "mode": "overview",
        "panel_mode": _artifact_mode(artifact),
        "artifact": _artifact_meta(artifact, artifact_path),
        "trust_banner": TRUST_BANNER,
        "trust": dict(artifact["trust"]),
        "scope": artifact.get("scope"),
        "years": years_table,
        "metrics_catalog": artifact["metrics_catalog"],
        "coverage": coverage,
        "not_covered": artifact.get("not_covered", []),
        "limitations": artifact.get("limitations", []),
        "provenance_summary": _provenance_summary(artifact),
    }


def _provenance_summary(artifact: dict[str, Any]) -> dict[str, Any]:
    prov = artifact.get("provenance") or {}
    engine = prov.get("engine") or {}
    summary = {
        k: prov.get(k)
        for k in ("source", "builder", "built_at", "data_snapshot_hash", "taxonomy_basis", "warnings")
    }
    summary.update({
        "engine_version": engine.get("engine_version") or prov.get("engine_version"),
        "formula_version": (
            engine.get("panel_formula_version") or engine.get("formula_version")
            or prov.get("formula_version")
        ),
        "guard": engine.get("guard") or prov.get("guard"),
    })
    return summary


def _year_meta(yobj: dict[str, Any]) -> dict[str, Any]:
    return {
        k: yobj.get(k)
        for k in (
            "target_year", "as_of", "taxonomy", "mode", "backtest_eligible", "verdict",
            "reason_codes", "run_id", "engine_version", "formula_version", "config_hash",
            "snapshot_hash", "result_hash", "n_universe_listed_asof", "n_industry_unknown",
            "n_industries", "n_stocks_mapped", "panel_warnings", "panel_notes",
            "run_artifact", "taxonomy_note",
        )
    }


def query_year(artifact: dict[str, Any], year_key: str) -> dict[str, Any]:
    yobj = artifact["years"][year_key]
    meta = _year_meta(yobj)
    summary = yobj.get("metric_summary")
    if not isinstance(summary, dict) or not summary:
        summary = _compute_metric_summary(yobj["industries"], artifact["metrics_catalog"])
    cov = _coverage_summary(yobj)
    return {
        "mode": "year",
        "panel_mode": yobj.get("mode"),
        "year": int(year_key),
        "target_year": int(year_key),
        "as_of": yobj.get("as_of"),
        "taxonomy": yobj.get("taxonomy"),
        "taxonomy_versions": sorted({r.get("taxonomy_version") for r in yobj["industries"]}),
        "year_meta": meta,
        "industries": yobj["industries"],
        "metric_summary": summary,
        "coverage": cov,
        "label_profile": yobj.get("label_profile"),
        "non_pit_latest_only_derived_inputs": yobj.get("non_pit_latest_only_derived_inputs"),
        "metrics_catalog": artifact["metrics_catalog"],
    }


def query_metric(
    artifact: dict[str, Any],
    *,
    metric: str,
    min_value: float | None,
    max_value: float | None,
    year_key: str | None,
    industry_code: str | None = None,
    ascending: bool = False,
    sort_mode: str = "value",
) -> dict[str, Any]:
    meta = _require_metric(artifact, metric)
    assert meta is not None
    entries = _collect_metric_entries(
        artifact, metric, year_key=year_key, industry_code=industry_code
    )
    with_value = [e for e in entries if e["value"] is not None]
    nulls = [e for e in entries if e["value"] is None]
    matched, null_excluded = _threshold_filter(entries, min_value, max_value)
    threshold_applied = min_value is not None or max_value is not None
    if sort_mode == "year":
        matched_w = sorted(matched, key=lambda e: (int(e["year"]), str(e["code"])))
        nulls_sorted = sorted(nulls, key=lambda e: (int(e["year"]), str(e["code"])))
        order = "year_asc"
        rows = matched_w + ([] if threshold_applied else nulls_sorted)
    else:
        descending = _order_flag(meta, ascending)
        matched_w, _ = _split_sorted(matched, descending)
        nulls_sorted = sorted(nulls, key=lambda e: (int(e["year"]), str(e["code"])))
        order = "value_desc" if descending else "value_asc"
        rows = matched_w + ([] if threshold_applied else nulls_sorted)
    return {
        "mode": "metric",
        "metric": metric,
        "metric_meta": meta,
        "year": int(year_key) if year_key is not None else None,
        "industry": industry_code,
        "min": min_value,
        "max": max_value,
        "threshold_applied": threshold_applied,
        "order": order,
        "direction": meta.get("direction"),
        "unit": meta.get("unit"),
        "n_considered": len(entries),
        "n_with_value": len(with_value),
        "n_null": len(nulls),
        "n_matched": len(matched),
        "n_null_excluded_by_threshold": null_excluded,
        "nulls_included_in_rows": not threshold_applied,
        "rows": rows,
    }


def query_top(
    artifact: dict[str, Any],
    *,
    metric: str,
    min_value: float | None,
    max_value: float | None,
    year_key: str | None,
    n: int,
    ascending: bool,
) -> dict[str, Any]:
    meta = _require_metric(artifact, metric)
    assert meta is not None
    year_selection = "specified_year"
    if year_key is None:
        year_key = _sorted_year_keys(artifact)[-1]
        year_selection = "latest_year_default"
    entries = _collect_metric_entries(artifact, metric, year_key=year_key)
    matched, null_excluded = _threshold_filter(entries, min_value, max_value)
    descending = _order_flag(meta, ascending)
    ordered, _ = _split_sorted(matched, descending)
    chosen = ordered[:n]
    top_rows = [{"rank": i + 1, **e} for i, e in enumerate(chosen)]
    return {
        "mode": "top",
        "metric": metric,
        "metric_meta": meta,
        "year": int(year_key),
        "target_year": int(year_key),
        "as_of": artifact["years"][year_key].get("as_of"),
        "taxonomy": artifact["years"][year_key].get("taxonomy"),
        "year_selection": year_selection,
        "requested_top": n,
        "ascending": ascending,
        "order": "value_desc" if descending else "value_asc",
        "direction": meta.get("direction"),
        "unit": meta.get("unit"),
        "min": min_value,
        "max": max_value,
        "threshold_applied": min_value is not None or max_value is not None,
        "n_considered": len(entries),
        "n_with_value": sum(1 for e in entries if e["value"] is not None),
        "n_null": sum(1 for e in entries if e["value"] is None),
        "n_matched": len(matched),
        "n_null_excluded_by_threshold": null_excluded,
        "n_returned": len(top_rows),
        "rows": top_rows,
    }


def query_industry(
    artifact: dict[str, Any],
    *,
    code: str,
    year_key: str | None,
    metric: str | None,
    min_value: float | None,
    max_value: float | None,
    ascending: bool,
) -> dict[str, Any]:
    year_keys = [year_key] if year_key is not None else _sorted_year_keys(artifact)
    modes = {str(artifact["years"][yk].get("mode")) for yk in year_keys}
    panel_mode = next(iter(modes)) if len(modes) == 1 else "mixed"
    names: set[str] = set()
    for yk in year_keys:
        for row in artifact["years"][yk]["industries"]:
            if row["industry_code"] == code:
                names.add(row["industry_name"])
    if metric is not None:
        meta = _require_metric(artifact, metric)
        assert meta is not None
        entries = _collect_metric_entries(
            artifact, metric, year_key=year_key, industry_code=code
        )
        matched, null_excluded = _threshold_filter(entries, min_value, max_value)
        threshold_applied = min_value is not None or max_value is not None
        matched_w = sorted(matched, key=lambda e: int(e["year"]))
        nulls_sorted = sorted(
            [e for e in entries if e["value"] is None], key=lambda e: int(e["year"])
        )
        rows = matched_w + ([] if threshold_applied else nulls_sorted)
        return {
            "mode": "industry",
            "panel_mode": panel_mode,
            "industry_code": code,
            "industry_name": sorted(names)[-1] if names else code,
            "industry_names": sorted(names),
            "year": int(year_key) if year_key is not None else None,
            "metric": metric,
            "metric_meta": meta,
            "min": min_value,
            "max": max_value,
            "threshold_applied": threshold_applied,
            "order": "year_asc",
            "unit": meta.get("unit"),
            "direction": meta.get("direction"),
            "n_years": len(entries),
            "n_with_value": sum(1 for e in entries if e["value"] is not None),
            "n_matched": len(matched),
            "n_null_excluded_by_threshold": null_excluded,
            "rows": rows,
        }
    history: list[dict[str, Any]] = []
    present_years: list[int] = []
    missing_years: list[int] = []
    for yk in year_keys:
        yobj = artifact["years"][yk]
        found = [r for r in yobj["industries"] if r["industry_code"] == code]
        if not found:
            missing_years.append(int(yk))
            continue
        present_years.append(int(yk))
        row = found[0]
        history.append({
            "year": int(yk),
            "target_year": int(yk),
            "mode": yobj.get("mode"),
            "as_of": yobj.get("as_of"),
            "taxonomy": yobj.get("taxonomy"),
            "taxonomy_version": row.get("taxonomy_version"),
            "industry_code": row["industry_code"],
            "industry_name": row["industry_name"],
            "n_stocks": row.get("n_stocks"),
            "n_financial_valid": row.get("n_financial_valid"),
            "n_price_valid": row.get("n_price_valid"),
            "metrics": row["metrics"],
            "annual_metric_value_source_counts": row.get("annual_metric_value_source_counts"),
            "warnings": row.get("warnings"),
        })
    return {
        "mode": "industry",
        "panel_mode": panel_mode,
        "industry_code": code,
        "industry_names": sorted(names),
        "year": int(year_key) if year_key is not None else None,
        "metric": None,
        "n_years": len(present_years),
        "present_years": present_years,
        "missing_years": missing_years,
        "metrics_catalog": artifact["metrics_catalog"],
        "history": history,
    }


# ── 文本渲染 ──────────────────────────────────────────────────────────────


def _null_reason_lines(
    year_obj: dict[str, Any], metric_names: tuple[str, ...] | list[str], label: str,
    catalog: dict[str, Any] | None = None,
) -> list[str]:
    catalog = catalog or METRIC_CATALOG
    parts: list[str] = []
    for row in year_obj["industries"]:
        code = row["industry_code"]
        for metric in metric_names:
            cell = row["metrics"][metric]
            if cell.get("value") is None:
                short = catalog.get(metric, {}).get("short", metric)
                parts.append(f"{code}·{short}={cell.get('null_reason') or 'uncomputable'}")
    if not parts:
        return []
    return [f"  空值原因（{label}；null 不填 0）: " + "; ".join(parts)]


def render_overview(artifact: dict[str, Any], artifact_path: str | Path,
                    result: dict[str, Any]) -> list[str]:
    lines = _banner_lines()
    meta = result["artifact"]
    lines.append(f"Artifact: {meta['path']}")
    lines.append(
        f"schema_version={meta['schema_version']}  artifact_id={meta['artifact_id']}  "
        f"generated_at={meta['generated_at']}"
    )
    scope = result.get("scope") or {}
    prov = result.get("provenance_summary") or {}
    lines.append(
        "数据来源: "
        f"source={prov.get('source')}  data_snapshot_hash={prov.get('data_snapshot_hash')}  "
        f"engine_version={prov.get('engine_version')}  formula_version={prov.get('formula_version')}"
    )
    lines.append(
        f"范围: target_years={scope.get('target_years')}  as_of={scope.get('as_of_by_target_year')}  "
        f"level={scope.get('level')}  lookback_years={scope.get('lookback_years')}  "
        f"hurdle={scope.get('hurdle')} ({scope.get('hurdle_basis')})  "
        f"mode={scope.get('mode')} ({_mode_description(scope.get('mode'))})"
    )
    note = scope.get("taxonomy_switch_note")
    if note:
        lines.append(f"taxonomy: {note}")
    lines.append("")
    lines.append("【年度覆盖概览】")
    table_rows = []
    for y in result["years"]:
        table_rows.append([
            y["target_year"], y["as_of"], y["taxonomy"], y.get("mode"), y["verdict"],
            y["n_industries"], y["n_universe_listed_asof"], y["n_industry_unknown"],
            f"{y['ok_cells']}/{y['cells']}",
            f"{(y['ok_rate'] or 0) * 100:.1f}%",
            y["run_id"] or "",
        ])
    lines += _render_table(
        ["目标年", "as_of", "taxonomy", "mode", "verdict", "行业数", "上市数", "行业未知", "ok格", "ok率", "run_id"],
        table_rows,
        ["right", "left", "left", "left", "left", "right", "right", "right", "right", "right", "left"],
    )
    _cov_all = result.get("coverage") or {}
    if _cov_all.get("n_cells"):
        lines.append(
            f"合计: ok 格 {_cov_all.get('cells_ok')}/{_cov_all.get('n_cells')} "
            f"({((_cov_all.get('cells_ok_rate') or 0) * 100):.1f}%)；null 格 {_cov_all.get('cells_null')}（不填 0）。"
        )
    lines.append("")
    lines.append(f"【{len(result['metrics_catalog'])} 指标可用性（全部年份 × 行业 合计）】")
    cov = result.get("coverage") or {}
    by_metric = cov.get("by_metric") or {}
    rows = []
    for metric, meta_m in result["metrics_catalog"].items():
        acc = by_metric.get(metric) or {}
        reasons = acc.get("null_reasons") or {}
        rs = "; ".join(f"{k}×{v}" for k, v in reasons.items())
        rows.append([
            metric, meta_m["label"], meta_m["unit"],
            DIRECTION_NOTES.get(meta_m["direction"], meta_m["direction"]),
            acc.get("cells"), acc.get("ok"), acc.get("null"),
            f"{(acc.get('ok_rate') or 0) * 100:.1f}%" if acc.get("cells") else "n/a",
            rs or "",
        ])
    lines += _render_table(
        ["指标(metric)", "中文", "单位", "方向", "格数", "ok", "null", "ok率", "null 原因"],
        rows,
        ["left", "left", "left", "left", "right", "right", "right", "right", "left"],
    )
    lines.append("")
    lines.append("【指标口径（与引擎 compute_industry_panel 同一实现；不另写公式）】")
    for metric, meta_m in result["metrics_catalog"].items():
        lines.append(
            f"- {metric} | {meta_m['label']} | 单位={UNIT_NOTES.get(meta_m['unit'], meta_m['unit'])} "
            f"| 方向={DIRECTION_NOTES.get(meta_m['direction'], meta_m['direction'])}"
        )
        lines.append(f"    公式: {meta_m['formula']}")
    lines.append("")
    overview_modes = {str(y.get("mode")) for y in result["years"]}
    overview_mode = next(iter(overview_modes)) if len(overview_modes) == 1 else "mixed"
    lines.append(f"【taxonomy 切换与标签口径（{_mode_description(overview_mode)}，务必读）】")
    for y in result["years"]:
        yobj = artifact["years"][str(y["target_year"])]
        lp = yobj.get("label_profile")
        if not lp:
            continue
        rd = lp.get("report_date_counts") or {}
        rd_text = ", ".join(f"{k}×{v}" for k, v in rd.items())
        basis = ", ".join(f"{k}×{v}" for k, v in (lp.get("availability_basis_counts") or {}).items())
        lines.append(
            f"- target {y['target_year']} (as_of {y['as_of']}, {y['taxonomy']}): 选中标签 report_date={rd_text}; "
            f"available_at={lp.get('available_at_min')}..{lp.get('available_at_max')}; "
            f"basis={basis}; certified_true={lp.get('certified_true_count')}; "
            f"pit_verified={lp.get('pit_verified_true_count')}"
        )
    if overview_mode == "A":
        lines.append(
            "  说明: 成员为逐期 as-of 动态选择（每只股票取 available_at <= as_of 当日 15:00 的最新可得"
            "逐期标签），不是 latest-restated 回填；未认证近似、非 PIT 认证、不可回测。"
        )
    else:
        lines.append("  说明: 成员为每 taxonomy 最新标签回填；同 taxonomy 内各年成员相同，非逐期 as-of 历史分类。")
    lines.append("")
    lines.append("【未覆盖 / 只做近似（不造数）】")
    for item in result.get("not_covered") or []:
        lines.append(f"- {item.get('label')} [{item.get('metric')}]: {item.get('reason')}")
    lines.append("")
    lines.append("【局限与诚实边界】")
    for i, text in enumerate(result.get("limitations") or [], start=1):
        lines.append(f"{i}. {text}")
    lines.append("")
    lines.append("提示: --year YYYY 看年度表；--metric ... [--min/--max] 筛选；--industry ... 看多年历史；--top N 排序；--json 结构化输出。")
    return lines


def render_catalog(result: dict[str, Any]) -> list[str]:
    lines = _banner_lines()
    lines.append(f"【指标目录（{len(result['metrics_catalog'])} 个，均为引擎 industry_panel 输出）】")
    rows = []
    for metric, meta in result["metrics_catalog"].items():
        rows.append([
            metric, meta["label"], meta["unit"],
            DIRECTION_NOTES.get(meta["direction"], meta["direction"]), meta["formula"],
        ])
    lines += _render_table(["指标(metric)", "中文", "单位", "方向", "公式/口径"], rows)
    lines.append("")
    lines.append("【可用目标年（--year）与 as-of / taxonomy】")
    rows = []
    for y in result["years"]:
        rows.append([y["target_year"], y["as_of"], y["taxonomy"], y.get("mode"), y["verdict"]])
    lines += _render_table(["目标年", "as-of", "taxonomy", "mode", "verdict"], rows)
    return lines


def render_year(artifact: dict[str, Any], result: dict[str, Any]) -> list[str]:
    lines = _banner_lines()
    ym = result["year_meta"]
    cov = result["coverage"]
    mode = str(ym.get("mode") or result.get("panel_mode") or "L")
    label_heading = (
        "A as-of 未认证近似（available_at<=cutoff 动态成员）"
        if mode == "A" else "L latest-restated"
    )
    lines.append(
        f"【目标年 {result['year']}】 as_of={result['as_of']}  taxonomy={result['taxonomy']} "
        f"(versions={', '.join(result.get('taxonomy_versions') or [])})  mode={_mode_description(mode)}"
    )
    lines.append(
        f"verdict={ym.get('verdict')}  reason_codes={ym.get('reason_codes')}  run_id={ym.get('run_id')}"
    )
    lines.append(
        f"run_artifact={ym.get('run_artifact')}  snapshot_hash={ym.get('snapshot_hash')}  "
        f"result_hash={ym.get('result_hash')}"
    )
    lines.append(
        f"覆盖: 上市(as-of)={cov['n_universe_listed_asof']}  行业未知={cov['n_industry_unknown']}  "
        f"行业数={cov['n_industries']}  映射成员={cov['n_stocks_sum']}  "
        f"财务目标年有效合计={cov['n_financial_valid_sum']}  价格/股本有效合计={cov['n_price_valid_sum']}  "
        f"ok格={cov['ok_cells']}/{cov['cells']} ({(cov['ok_rate'] or 0) * 100:.1f}%)"
    )
    lines.append(
        "年度值来源类别合计: "
        + ", ".join(f"{k}={v}" for k, v in cov["annual_metric_value_source_counts_total"].items())
    )
    lp = result.get("label_profile") or {}
    if lp:
        rd = ", ".join(f"{k}×{v}" for k, v in (lp.get("report_date_counts") or {}).items())
        lines.append(
            f"行业标签({label_heading}): report_date={rd}; available_at={lp.get('available_at_min')}.."
            f"{lp.get('available_at_max')}; basis={lp.get('availability_basis_counts')}; "
            f"certified_true={lp.get('certified_true_count')}; pit_verified={lp.get('pit_verified_true_count')}"
        )
    lines.append(
        "标签成员口径: "
        + str(
            ym.get("taxonomy_note")
            or (ASOF_LABEL_TAXONOMY_NOTE if mode == "A" else LATEST_LABEL_TAXONOMY_NOTE)
        )
    )
    derived = result.get("non_pit_latest_only_derived_inputs") or {}
    if derived:
        lines.append(
            f"非 PIT 派生输入（仅 {mode} 描述性路径；NON_PIT）: "
            f"present={derived.get('present')}  fields_stock_year_counts={derived.get('fields_stock_year_counts')}  "
            f"n_stocks={derived.get('n_stocks')}  source={derived.get('source')}"
        )
        ledger = derived.get("ledger") or {}
        if ledger:
            lines.append(
                f"  ledger: n_rows={ledger.get('n_rows')}  fields={ledger.get('fields')}  sha256={ledger.get('sha256')}"
            )
    if result.get("taxonomy") == "capco_association":
        lines.append("  注意 taxonomy 切换：2024 目标年用 capco_association，与 2018–2023 的 csrc_2012 不可严格同比。")
    lines.append("")
    artifact_catalog = result.get("metrics_catalog") or artifact["metrics_catalog"]
    for title, dim_metrics in DIMENSION_BLOCKS:
        present = [m for m in dim_metrics if m in artifact_catalog]
        if not present:
            continue
        lines.append(f"【{title}】")
        headers = ["代码", "行业"] + [artifact_catalog[m]["short"] for m in present]
        aligns = ["left", "left"] + ["right"] * len(present)
        rows = []
        for row in result["industries"]:
            rows.append(
                [row["industry_code"], row["industry_name"]]
                + [_fmt_cell(row["metrics"][m]) for m in present]
            )
        lines += _render_table(headers, rows, aligns)
        lines += _null_reason_lines(
            result, present, title.split("（")[0], artifact_catalog
        )
        lines.append("")
    lines.append("【覆盖与年度值来源】")
    cov_rows = []
    for row in result["industries"]:
        c = row.get("coverage") or {}
        src = row.get("annual_metric_value_source_counts") or {}
        src_text = ", ".join(f"{k}={v}" for k, v in src.items())
        cov_rows.append([
            row["industry_code"], row["industry_name"], row.get("n_stocks"),
            row.get("n_financial_valid"), row.get("n_price_valid"),
            f"{(c.get('annual_report') or 0) * 100:.1f}%" if c.get("annual_report") is not None else "n/a",
            f"{(c.get('price_and_shares') or 0) * 100:.1f}%" if c.get("price_and_shares") is not None else "n/a",
            src_text,
        ])
    lines += _render_table(
        ["代码", "行业", "成员数", "财务目标年有效", "价格/股本有效", "财务覆盖率", "价格覆盖率", "目标年值来源计数"],
        cov_rows,
        ["left", "left", "right", "right", "right", "right", "right", "left"],
    )
    lines.append("")
    lines.append(
        "提示: null 单元格不填 0；n_effective 为实际有效样本、n_total 为披露基数；"
        "pe_percentile/pb_percentile 基于 5 个年末点；pe_10y_daily_percentile/pb_10y_daily_percentile "
        "基于 10 年日频（可用日数<60→null；加载窗不足→null history_before_loaded_window）；"
        "A/L 新构建只保留全行业市场份额未覆盖。完整口径见总览或 --json。"
    )
    return lines


def render_metric(result: dict[str, Any]) -> list[str]:
    lines = _banner_lines()
    meta = result["metric_meta"]
    lines.append(
        f"【指标筛选】 metric={result['metric']} ({meta['label']})  单位={UNIT_NOTES.get(meta['unit'], meta['unit'])}  "
        f"方向={DIRECTION_NOTES.get(meta.get('direction'), meta.get('direction'))}"
    )
    rng = []
    if result.get("min") is not None:
        rng.append(f"≥ {result['min']}")
    if result.get("max") is not None:
        rng.append(f"≤ {result['max']}")
    rng_text = " 且 ".join(rng) if rng else "无阈值（含 null 行）"
    lines.append(
        f"范围: 年份={'全部' if result.get('year') is None else result['year']}"
        f"{' / 行业=' + result['industry'] if result.get('industry') else ''}  "
        f"阈值=[{rng_text}]  排序={result['order']}（null 永远在后；不当作 0）"
    )
    lines.append(
        f"候选行业-年 {result['n_considered']} 行（有值 {result['n_with_value']}、null {result['n_null']}）；"
        f"命中 {result['n_matched']} 行；阈值排除 null {result['n_null_excluded_by_threshold']} 行。"
    )
    lines.append("")
    if not result["rows"]:
        lines.append("无匹配结果：没有行业在该指标/阈值/范围内满足条件。null 不参与阈值过滤、不填 0；可放宽 --min/--max 或换年份。")
        return lines
    table_rows = []
    for e in result["rows"]:
        status = "ok" if e["value"] is not None else f"null: {e['null_reason'] or 'uncomputable'}"
        table_rows.append([
            e["year"], e["code"], e["industry_name"],
            _fmt_value(e["value"], str(e["unit"] or "")),
            f"{e['n_effective']}/{e['n_total']}", status,
        ])
    lines += _render_table(
        ["目标年", "代码", "行业", "值", "有效/总数", "状态/原因"], table_rows,
        ["right", "left", "left", "right", "right", "left"],
    )
    lines.append("")
    lines.append("提示: ratio 值以小数显示（0.10=10%）；PE/PB 为倍；分位 0–100；HHI 0–10000 点。")
    return lines


def render_top(result: dict[str, Any]) -> list[str]:
    lines = _banner_lines()
    meta = result["metric_meta"]
    lines.append(
        f"【Top/Bottom 排名】 metric={result['metric']} ({meta['label']})  "
        f"年份={result['year']} (as_of={result['as_of']}, {result['taxonomy']}; "
        f"year_selection={result['year_selection']})  取前 {result['requested_top']} 名  "
        f"排序={result['order']}  {'（--ascending 反向/bottom 优先）' if result['ascending'] else '（默认方向优先）'}"
    )
    lines.append(
        f"候选 {result['n_considered']} 行；有值 {result['n_with_value']}、null {result['n_null']}；"
        f"阈值过滤后 {result['n_matched']} 行；返回 {result['n_returned']} 行。null 不入排名、不填 0。"
    )
    lines.append("")
    if not result["rows"]:
        lines.append("无匹配结果：该年没有行业在阈值/指标下有值。可放宽阈值或换年份。")
        return lines
    rows = []
    for e in result["rows"]:
        rows.append([
            e["rank"], e["code"], e["industry_name"],
            _fmt_value(e["value"], str(e["unit"] or "")),
            f"{e['n_effective']}/{e['n_total']}",
        ])
    lines += _render_table(
        ["排名", "代码", "行业", "值", "有效/总数"], rows,
        ["right", "left", "left", "right", "right"],
    )
    lines.append("")
    lines.append("提示: 排名仅按该指标数值/方向排序，是描述性研究辅助，不构成投资建议或 alpha。")
    return lines


def render_industry(result: dict[str, Any]) -> list[str]:
    lines = _banner_lines()
    label = f"{result['industry_code']} {('/'.join(result.get('industry_names') or []))}"
    mode = str(result.get("panel_mode") or "mixed")
    if mode == "A":
        membership_hint = (
            "A 模式逐期 as-of 未认证近似（每只股票取 available_at <= as_of 15:00 的最新可得逐期标签；"
            "非 PIT 认证，不可回测）。"
        )
    else:
        membership_hint = (
            "L 模式最新标签回填（每 taxonomy 最新），非逐期 as-of 历史成员，非 PIT。"
        )
    if result.get("metric") is not None:
        meta = result["metric_meta"]
        lines.append(
            f"【行业多年指标历史】 行业={label}  metric={result['metric']} ({meta['label']})  "
            f"单位={UNIT_NOTES.get(meta['unit'], meta['unit'])}  方向={DIRECTION_NOTES.get(meta.get('direction'), meta.get('direction'))}"
        )
        rng = []
        if result.get("min") is not None:
            rng.append(f"≥ {result['min']}")
        if result.get("max") is not None:
            rng.append(f"≤ {result['max']}")
        lines.append(
            f"范围: 年份={'全部' if result.get('year') is None else result['year']}  阈值={(' 且 '.join(rng) if rng else '无')}  "
            f"（阈值排除 null {result.get('n_null_excluded_by_threshold', 0)} 行；null 不填 0）"
        )
        lines.append(
            f"覆盖 {result['n_years']} 年；有值 {result['n_with_value']} 年；命中 {result['n_matched']} 年。"
        )
        lines.append("")
        if not result["rows"]:
            lines.append("无匹配结果：该行业在该指标/阈值/范围内没有可显示的年份。")
            return lines
        rows = []
        for e in result["rows"]:
            status = "ok" if e["value"] is not None else f"null: {e['null_reason'] or 'uncomputable'}"
            rows.append([
                e["year"], e["taxonomy"], _fmt_value(e["value"], str(e["unit"] or "")),
                f"{e['n_effective']}/{e['n_total']}", status,
            ])
        lines += _render_table(
            ["目标年", "taxonomy", "值", "有效/总数", "状态/原因"], rows,
            ["right", "left", "right", "right", "left"],
        )
        lines.append("")
        lines.append(
            "提示: 2018–2023 用 csrc_2012、2024 用 capco_association（taxonomy 切换不可严格同比）；"
            + membership_hint
        )
        return lines
    history = result.get("history") or []
    years = [h["year"] for h in history]
    lines.append(
        f"【行业多年历史】 行业={label}  覆盖年份={years}  (taxonomy: "
        + ", ".join(f"{h['year']}→{h['taxonomy']}" for h in history)
        + ")"
    )
    lines.append(
        "as_of: " + ", ".join(f"{h['year']}→{h['as_of']}" for h in history)
        + "；taxonomy 切换：2018–2023 用 csrc_2012、2024 用 capco_association（不可严格同比）；"
        + membership_hint
    )
    if result.get("missing_years"):
        lines.append(f"缺失年份（该行业在该年无行，不填数）: {result['missing_years']}")
    lines.append("")
    if not history:
        lines.append("无该行业数据行。")
        return lines
    catalog = result.get("metrics_catalog") or METRIC_CATALOG
    headers = ["指标(metric)", "单位"] + [str(y) for y in years]
    rows: list[list[Any]] = []
    for metric in catalog:
        meta = catalog[metric]
        rows.append(
            [f"{metric} · {meta['short']}", meta["unit"]]
            + [_fmt_cell(h["metrics"][metric]) for h in history]
        )
    rows.append(["—— 覆盖 ——", ""] + ["" for _ in years])
    rows.append(["成员数 n_stocks", "count"] + [str(h.get("n_stocks")) for h in history])
    rows.append(["财务目标年有效", "count"] + [str(h.get("n_financial_valid")) for h in history])
    rows.append(["价格/股本有效", "count"] + [str(h.get("n_price_valid")) for h in history])
    rows.append(["mode", ""] + [str(h.get("mode")) for h in history])
    rows.append(["taxonomy", ""] + [str(h["taxonomy"]) for h in history])
    rows.append(["taxonomy_version", ""] + [str(h.get("taxonomy_version")) for h in history])
    lines += _render_table(headers, rows, ["left", "left"] + ["right"] * len(years))
    null_parts = []
    for h in history:
        for metric in catalog:
            cell = h["metrics"][metric]
            if cell.get("value") is None:
                null_parts.append(
                    f"{h['year']}·{catalog[metric]['short']}={cell.get('null_reason') or 'uncomputable'}"
                )
    if null_parts:
        lines.append("")
        lines.append("空值原因（null 不填 0）: " + "; ".join(null_parts))
    lines.append("")
    lines.append("提示: ratio=小数（0.10=10%）；x=倍；percentile 0–100；HHI 0–10000 点；count=年数。")
    lines.append("未覆盖: 全行业市场份额等（见总览 not_covered）；本表非投资建议。")
    return lines


# ── 构建（只读数据 → 写 planning artifact；不写 DB）───────────────────────


def _parse_years(spec: str | None) -> list[int]:
    if spec is None or not str(spec).strip():
        return list(DEFAULT_TARGET_YEARS)
    text = str(spec).strip().replace(" ", "")
    years: list[int] = []
    for part in text.split(","):
        if "-" in part:
            pieces = part.split("-")
            if len(pieces) != 2 or not all(p.isdigit() for p in pieces):
                raise ScreenError(f"--years 无法解析: {spec!r}（例: 2018-2024 或 2018,2020,2024）")
            lo, hi = int(pieces[0]), int(pieces[1])
            if lo > hi:
                raise ScreenError(f"--years 区间倒置: {part!r}")
            years.extend(range(lo, hi + 1))
        elif part.isdigit():
            years.append(int(part))
        else:
            raise ScreenError(f"--years 无法解析: {spec!r}（例: 2018-2024 或 2018,2020,2024）")
    years = sorted(set(years))
    if not years:
        raise ScreenError("--years 为空")
    for y in years:
        if y < 1995 or y > 2025:
            raise ScreenError(f"--years 目标年 {y} 超出支持范围（1995–2025）；as-of 为次年 5 月 6 日")
    return years


def _build_definition(
    base_def: dict[str, Any], *, target_year: int, as_of: date, taxonomy: str,
    level: str, lookback_years: int, hurdle: float, hurdle_basis: str,
    membership: str = "latest",
) -> dict[str, Any]:
    membership = _validate_membership(membership)
    panel_mode = _panel_mode_for_membership(membership)
    definition = copy.deepcopy(base_def)
    definition["mode"] = "industry_panel"
    if panel_mode == "A":
        definition["name"] = (
            f"industry_history_{target_year}_{taxonomy}_{as_of.isoformat()}_A_asof_uncertified_approx"
        )
    else:
        definition["name"] = (
            f"industry_history_{target_year}_{taxonomy}_{as_of.isoformat()}_L_research_approx"
        )
    definition["market"] = {
        **definition.get("market", {}),
        "taxonomy": taxonomy,
        "level": level,
        "lookback_years": lookback_years,
        "hurdle": hurdle,
        "hurdle_basis": hurdle_basis,
    }
    definition["panel"] = {
        "mode": panel_mode,
        "as_of": as_of.isoformat(),
        "taxonomy": taxonomy,
        "level": level,
        "lookback_years": lookback_years,
        "hurdle": hurdle,
        "hurdle_basis": hurdle_basis,
    }
    definition["formation"] = {
        "frequency": "annual",
        "start": f"{target_year}-01-01",
        "end": f"{target_year}-12-31",
        "holding_days": 250,
    }
    definition["walk_forward"] = None
    definition["rule_selected_on"] = None
    definition["rule_selection"] = None
    if panel_mode == "A":
        panel_purpose = (
            "industry history research approximation (D7): A as-of uncertified approximation; "
            "dynamic as-of industry membership (available_at <= as_of cutoff proxy; CSMAR Indcd labels "
            "certified=False); l_descriptive original-first financials (allow_latest=True; cutoff=as_of 15:00 "
            "still enforced) + not_mapped derived ledger (cutoff-filtered, NON_PIT); "
            "NOT PIT certified; NOT backtest eligible; NOT alpha; NOT investment advice"
        )
        panel_note = (
            "research approximation; A as-of uncertified dynamic membership; taxonomy labels certified=False "
            "(available_at proxy); l_descriptive original-first + cutoff + not_mapped derived ledger "
            "(cutoff-filtered); NOT PIT certified; NOT backtest eligible; NOT alpha; "
            "not for A/B backtest or investment advice"
        )
    else:
        panel_purpose = (
            "industry history research approximation (D5): L latest-restated descriptive; "
            "non-certified taxonomy labels (available_at proxy); original-first cleaned financials; "
            "NOT PIT; NOT backtest eligible; NOT alpha; NOT investment advice"
        )
        panel_note = (
            "research approximation; taxonomy labels certified=False; L latest-restated labels; "
            "not for A/B backtest or investment advice"
        )
    definition["research"] = {
        "run_ablation": False,
        "panel_purpose": panel_purpose,
    }
    definition["panel_note"] = panel_note
    return definition


def _label_profile(
    data: Any, *, as_of: date, taxonomy: str, level: str, membership: str = "latest"
) -> dict[str, Any]:
    """实际选中的行业标签（与 compute_industry_panel 同口径）。

    A：as_of 当日 15:00 cutoff 下 available_at<=cutoff 的最新可得逐期标签（allow_latest=False）；
    L：无 cutoff、per-taxonomy 最新标签（latest-restated）。
    """
    membership = _validate_membership(membership)
    cutoff = (
        datetime(as_of.year, as_of.month, as_of.day, 15, 0)
        if membership == "asof" else None
    )
    allow_latest = membership == "latest"
    listed = [sec for sec in data.securities() if sec.is_listed_as_of(as_of)]
    report_dates: Counter[str] = Counter()
    bases: Counter[str] = Counter()
    available: list[datetime] = []
    n_with_label = 0
    n_unknown = 0
    certified_true = 0
    pit_verified_true = 0
    for sec in listed:
        obs = data.industry_as_of(
            sec.stock_code, cutoff, taxonomy=taxonomy, level=level,
            certified_only=False, allow_latest=allow_latest,
        )
        if obs is None:
            n_unknown += 1
            continue
        n_with_label += 1
        report_dates[obs.report_date.isoformat()] += 1
        available.append(obs.available_at)
        bases[obs.availability_basis or ""] += 1
        certified_true += int(bool(obs.certified))
        pit_verified_true += int(bool(obs.pit_verified))
    return {
        "taxonomy": taxonomy,
        "level": level,
        "selection": (
            (
                "A as-of uncertified: per-stock latest label with available_at <= as_of 15:00 cutoff "
                "(certified_only=False, allow_latest=False); dynamic as-of membership; "
                "uncertified approximation, NOT PIT certified"
            )
            if membership == "asof"
            else (
                "L latest-restated: per-stock latest label for this taxonomy with no cutoff "
                "(max report_date, available_at, evidence_id); NOT as-of historical membership"
            )
        ),
        "n_listed_asof": len(listed),
        "n_with_label": n_with_label,
        "n_unknown": n_unknown,
        "report_date_counts": dict(sorted(report_dates.items())),
        "available_at_min": min(available).isoformat() if available else None,
        "available_at_max": max(available).isoformat() if available else None,
        "availability_basis_counts": dict(sorted(bases.items())),
        "certified_true_count": certified_true,
        "pit_verified_true_count": pit_verified_true,
    }


def _industry_row(row: dict[str, Any]) -> dict[str, Any]:
    """把引擎 panel row 收敛为 artifact 的行业行（保留 details 供复算/审计）。"""
    details = row.get("details") or {}
    return {
        "industry_code": row.get("industry_code"),
        "industry_name": row.get("industry_name"),
        "taxonomy": row.get("taxonomy"),
        "taxonomy_version": row.get("taxonomy_version"),
        "level": row.get("level"),
        "mode": row.get("mode"),
        "backtest_eligible": row.get("backtest_eligible"),
        "n_stocks": row.get("n_stocks"),
        "n_financial_valid": row.get("n_financial_valid"),
        "n_price_valid": row.get("n_price_valid"),
        "coverage": details.get("coverage"),
        "metrics": row.get("metrics"),
        "annual_metric_value_source_counts": row.get("annual_metric_value_source_counts"),
        "details": details,
        "warnings": row.get("warnings"),
        "formula_version": row.get("formula_version"),
    }


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _write_csv(artifact: dict[str, Any], path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    metric_names = list(artifact["metrics_catalog"])
    fields = [
        "target_year", "as_of", "taxonomy", "taxonomy_version", "industry_code", "industry_name",
        "n_stocks", "n_financial_valid", "n_price_valid", "annual_report_coverage",
        "price_and_shares_coverage",
    ] + metric_names + ["null_reasons"]
    written = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        for year_key in _sorted_year_keys(artifact):
            yobj = artifact["years"][year_key]
            for row in yobj["industries"]:
                cov = row.get("coverage") or {}
                metrics = row["metrics"]
                nulls = []
                values: list[str] = []
                for metric in metric_names:
                    cell = metrics[metric]
                    if cell.get("value") is None:
                        values.append("")
                        nulls.append(f"{metric}:{cell.get('null_reason') or 'uncomputable'}")
                    else:
                        values.append(str(cell["value"]))
                writer.writerow([
                    year_key, yobj.get("as_of"), yobj.get("taxonomy"), row.get("taxonomy_version"),
                    row["industry_code"], row["industry_name"], row.get("n_stocks"),
                    row.get("n_financial_valid"), row.get("n_price_valid"),
                    "" if cov.get("annual_report") is None else round(float(cov["annual_report"]), 6),
                    "" if cov.get("price_and_shares") is None else round(float(cov["price_and_shares"]), 6),
                    *values, ";".join(nulls),
                ])
                written += 1
    return written


def build_history(
    *,
    source: str = "db",
    db_path: str | Path | None = None,
    staging_dir: str | Path | None = None,
    output: str | Path | None = None,
    years: list[int] | None = None,
    hurdle: float = 0.10,
    lookback_years: int = 5,
    level: str = "L1",
    membership: str = "asof",
    date_from: str | None = None,
    date_to: str | None = None,
    runs_dir: str | Path | None = None,
    write_csv: bool = False,
    csv_path: str | Path | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    """重算 industry_history artifact：单进程加载一次数据，逐 as-of 年调用 run_backtest（panel A 或 L）。"""
    from app.core.backtest import run_backtest
    from app.core.backtest.contracts import ENGINE_VERSION, PANEL_FORMULA_VERSION, BacktestError

    def log(msg: str) -> None:
        if verbose:
            print(f"[build] {msg}", file=sys.stderr, flush=True)

    if source not in ("db", "staging"):
        raise ScreenError(f"--source 非法: {source!r}（只支持 db|staging）")
    if not _is_number(hurdle) or float(hurdle) < 0:
        raise ScreenError(f"--hurdle 必须是 ≥0 的有限数值，得到 {hurdle!r}")
    if not isinstance(lookback_years, int) or lookback_years < 1:
        raise ScreenError(f"--lookback-years 必须是正整数，得到 {lookback_years!r}")
    if level != "L1":
        raise ScreenError(f"--level 目前只支持 L1（L2 未在本次 25 指标面板中产出），得到 {level!r}")
    membership = _validate_membership(membership)
    panel_mode = _panel_mode_for_membership(membership)
    target_years = sorted(set(years or list(DEFAULT_TARGET_YEARS)))
    as_of_by_year = {str(y): _as_of_for_target_year(y) for y in target_years}
    taxonomy_by_year = {str(y): _taxonomy_for_as_of(as_of_by_year[str(y)]) for y in target_years}
    min_as_of = min(as_of_by_year.values())
    max_as_of = max(as_of_by_year.values())
    history_years = max(lookback_years, 10)
    effective_from = date_from or _default_date_from(min_as_of, lookback_years)
    effective_to = date_to or max_as_of.isoformat()
    output_path = Path(output).expanduser() if output else _default_artifact_for(membership)
    runs_root = Path(runs_dir).expanduser() if runs_dir else output_path.parent / "runs"
    if db_path is None:
        db_path = _default_db_path()
    if staging_dir is None:
        staging_dir = DEFAULT_STAGING
    as_of_text = {k: v.isoformat() for k, v in as_of_by_year.items()}

    log(f"target_years={target_years}; as_of_by_year={as_of_text}")
    log(f"taxonomy_by_year={taxonomy_by_year}; lookback={lookback_years}; hurdle={hurdle}; level={level}")
    log(f"membership={membership}; panel_mode={panel_mode}; labels={panel_mode} mode")
    log(
        f"source={source}; date_from={effective_from}; date_to={effective_to}; "
        f"lookback={lookback_years}; extended_history_years={history_years}; output={output_path}"
    )
    t0 = time.time()
    data_source: dict[str, Any] = {
        "source": source,
        "date_from": effective_from,
        "date_to": effective_to,
        "stock_codes": "all",
        "benchmark_id": "000300",
    }
    data: Any = None
    if source == "db":
        try:
            from app.core.backtest.db_source import from_backtest_db
        except ImportError as exc:
            raise ScreenError(f"--source db 不可用：无法导入 app.core.backtest.db_source ({exc})") from exc
        db_file = Path(db_path).expanduser().resolve()
        data_source["db_path"] = str(db_file)
        log(f"loading DB backtest schema read-only: {db_file} ...")
        try:
            data = from_backtest_db(
                db_file, stock_codes=None, date_from=effective_from, date_to=effective_to,
                benchmark_id="000300",
            )
        except BacktestError as exc:
            raise ScreenError(f"从 DB 读取 backtest schema 失败: {exc}") from exc
    else:
        try:
            from app.core.backtest.staging import from_backtest_staging
        except ImportError as exc:
            raise ScreenError(f"无法导入 app.core.backtest.staging: {exc}") from exc
        staging_root = Path(staging_dir).expanduser().resolve()
        data_source["staging_dir"] = str(staging_root)
        log(f"loading staging parquet: {staging_root} ...")
        try:
            data = from_backtest_staging(
                staging_root, stock_codes=None, date_from=effective_from, date_to=effective_to,
                benchmark_id="000300",
            )
        except BacktestError as exc:
            raise ScreenError(f"从 staging 加载失败: {exc}") from exc
    load_seconds = time.time() - t0
    try:
        snapshot_manifest = data.snapshot_manifest()
        staging_warnings = list(data.staging_warnings)
        staging_manifest = data.staging_manifest()
    except Exception as exc:  # noqa: BLE001
        raise ScreenError(f"读取数据快照/来源清单失败: {type(exc).__name__}: {exc}") from exc
    log(
        f"loaded in {load_seconds:.1f}s; snapshot_hash={snapshot_manifest.get('snapshot_hash')}; "
        f"counts={snapshot_manifest.get('counts')}; warnings={len(staging_warnings)}"
    )

    base_def = _read_json_file(L_DEFINITION_TEMPLATE, "L 定义模板")
    if not isinstance(base_def, dict):
        raise ScreenError(f"L 定义模板不是 JSON 对象: {L_DEFINITION_TEMPLATE}")
    label_taxonomy_note = (
        ASOF_LABEL_TAXONOMY_NOTE if panel_mode == "A" else LATEST_LABEL_TAXONOMY_NOTE
    )
    year_objects: dict[str, Any] = {}
    run_artifacts: dict[str, str] = {}
    snapshot_hashes: set[str] = set()
    source_snapshot_hash = snapshot_manifest.get("snapshot_hash")
    for target in target_years:
        yk = str(target)
        as_of = as_of_by_year[yk]
        taxonomy = taxonomy_by_year[yk]
        definition = _build_definition(
            base_def, target_year=target, as_of=as_of, taxonomy=taxonomy, level=level,
            lookback_years=lookback_years, hurdle=float(hurdle), hurdle_basis="after_tax",
            membership=membership,
        )
        t1 = time.time()
        log(f"computing target_year={target} as_of={as_of.isoformat()} taxonomy={taxonomy} mode={panel_mode} ...")
        try:
            run = run_backtest(definition, data)
        except BacktestError as exc:
            raise ScreenError(f"target_year={target} industry_panel 运行失败: {exc}") from exc
        elapsed = time.time() - t1
        payload = run["payload"]
        if payload.get("mode") != panel_mode or payload.get("backtest_eligible") is not False:
            raise ScreenError(
                f"target_year={target}: 引擎返回 mode={payload.get('mode')!r} "
                f"backtest_eligible={payload.get('backtest_eligible')!r}，不是请求的 {panel_mode} 研究用近似路径"
            )
        if payload.get("taxonomy") != taxonomy:
            raise ScreenError(
                f"target_year={target}: payload.taxonomy={payload.get('taxonomy')!r} 与请求 {taxonomy!r} 不一致"
            )
        if payload.get("as_of_date") != as_of.isoformat() or payload.get("target_year") != target:
            raise ScreenError(
                f"target_year={target}: payload as_of/target_year 不一致: "
                f"{payload.get('as_of_date')!r}/{payload.get('target_year')!r}"
            )
        rows = payload.get("rows") or []
        if not rows:
            raise ScreenError(
                f"target_year={target} as_of={as_of.isoformat()} taxonomy={taxonomy}: 无行业行"
                "（不可生成空面板；请检查 taxonomy/数据）"
            )
        for row in rows:
            if row.get("mode") != panel_mode or row.get("backtest_eligible") is not False:
                raise ScreenError(
                    f"target_year={target}: 行业行 {row.get('industry_code')} 不是 {panel_mode}/非回测"
                )
        industries = [_industry_row(row) for row in rows]
        snap = run.get("snapshot_hash")
        snapshot_hashes.add(str(snap))
        if source_snapshot_hash is not None and snap != source_snapshot_hash:
            raise ScreenError(
                f"target_year={target}: run snapshot_hash={snap} 与 data.snapshot_manifest()="
                f"{source_snapshot_hash} 不一致（数据快照计算不稳定）"
            )
        run_file = runs_root / (
            f"panel_A_{as_of.isoformat()}_{taxonomy}_A.json"
            if panel_mode == "A"
            else f"panel_L_{as_of.isoformat()}_{taxonomy}.json"
        )
        _write_json(run_file, run)
        try:
            run_artifact = os.path.relpath(run_file, output_path.parent)
        except ValueError:
            run_artifact = str(run_file)
        run_artifacts[yk] = run_artifact
        label_profile = _label_profile(
            data, as_of=as_of, taxonomy=taxonomy, level=level, membership=membership
        )
        cov = _coverage_summary({
            "industries": industries,
            "n_universe_listed_asof": payload.get("n_universe_listed_asof"),
            "n_industry_unknown": payload.get("n_industry_unknown"),
        })
        metric_summary = _compute_metric_summary(industries, METRIC_CATALOG)
        derived = payload.get("non_pit_latest_only_derived_inputs")
        year_objects[yk] = {
            "target_year": target,
            "as_of": as_of.isoformat(),
            "taxonomy": taxonomy,
            "taxonomy_versions": sorted({r.get("taxonomy_version") for r in industries}),
            "mode": panel_mode,
            "backtest_eligible": False,
            "verdict": run.get("verdict"),
            "reason_codes": run.get("reason_codes") or [],
            "run_id": run.get("run_id"),
            "engine_version": run.get("engine_version"),
            "formula_version": payload.get("formula_version"),
            "config_hash": run.get("config_hash"),
            "snapshot_hash": snap,
            "result_hash": run.get("result_hash"),
            "n_universe_listed_asof": payload.get("n_universe_listed_asof"),
            "n_industry_unknown": payload.get("n_industry_unknown"),
            "n_industries": len(industries),
            "n_stocks_mapped": cov["n_stocks_sum"],
            "industries": industries,
            "metric_summary": metric_summary,
            "coverage": cov,
            "label_profile": label_profile,
            "panel_warnings": payload.get("warnings") or [],
            "panel_notes": payload.get("panel_notes") or {},
            "non_pit_latest_only_derived_inputs": derived,
            "definition": run.get("definition"),
            "run_artifact": run_artifact,
            "taxonomy_note": label_taxonomy_note,
        }
        ok_cells = cov["ok_cells"]
        total_cells = cov["cells"]
        log(
            f"done target_year={target}: rows={len(industries)} universe={payload.get('n_universe_listed_asof')} "
            f"unknown={payload.get('n_industry_unknown')} ok_cells={ok_cells}/{total_cells} "
            f"verdict={run.get('verdict')} elapsed={elapsed:.1f}s run_id={run.get('run_id')}"
        )
    if len(snapshot_hashes) != 1 and snapshot_hashes:
        raise ScreenError(f"各年 run 的 snapshot_hash 不一致: {sorted(snapshot_hashes)}")
    built_at = datetime.now().astimezone().isoformat(timespec="seconds")
    if panel_mode == "A":
        guard = {
            "path": (
                "app/core/backtest/fundamentals.py::annual_l_latest_allowed + "
                "annual_period_financial_at (l_descriptive original-first; allow_latest=True; "
                "cutoff = as_of 15:00 still enforced)"
            ),
            "policy": (
                "l_descriptive / original-first (allow_latest=True; cutoff = as_of 15:00 still enforced): "
                "keep original_confirmed×first_observed|original|correction and "
                "same_day_quarterly_prior_year×first_observed|original; exclude unverified "
                "restatement/later revision/later observed; null on missing (no suspect/zero fill); "
                "plus separate not_mapped derived ledger (interest_bearing_debt/capex) merged for "
                "allow_latest only and cutoff-filtered (available_at <= cutoff); NON_PIT; "
                "NOT PIT certified; NOT backtest eligible"
            ),
        }
        panel_mode_text = (
            "A (as-of uncertified approximation; dynamic as-of membership via available_at<=as_of 15:00 "
            "label proxy; certified=False; pit_verified=False; financial l_descriptive original-first + cutoff "
            "+ not_mapped derived ledger cutoff-filtered; NOT PIT certified; NOT backtest eligible)"
        )
        annual_policy_text = (
            "l_descriptive original-first + cutoff + not_mapped derived ledger (cutoff-filtered); "
            "NOT PIT certified; NOT backtest eligible"
        )
        engine_mode_text = (
            "A; backtest_eligible=false; pit_only=false; latest_restated_used=false; "
            "certified=false; pit_verified=false"
        )
        taxonomy_basis_note = (
            "all labels certified=False; pit_verified=False; available_at from statutory deadline / "
            "annual-report visible proxy; A selects per-stock latest label with available_at <= as_of 15:00 "
            "cutoff (allow_latest=False); dynamic as-of membership, uncertified approximation, "
            "NOT PIT certified"
        )
        membership_selection = (
            "A as-of: per-stock latest label with available_at <= as_of 15:00 cutoff "
            "(certified_only=False, allow_latest=False); dynamic as-of membership; "
            "uncertified approximation, NOT PIT certified"
        )
        taxonomy_switch_note = ASOF_TAXONOMY_SWITCH_NOTE
    else:
        guard = {
            "path": "app/core/backtest/fundamentals.py::annual_l_latest_allowed",
            "policy": (
                "l_descriptive / original-first: keep original_confirmed×first_observed|original|correction "
                "and same_day_quarterly_prior_year×first_observed|original; exclude unverified "
                "restatement/later revision/later observed; null on missing (no suspect/zero fill)"
            ),
        }
        panel_mode_text = "L (latest-restated descriptive only)"
        annual_policy_text = "l_descriptive original-first (see guard)"
        engine_mode_text = "L; backtest_eligible=false; pit_only=false; latest_restated_used=true"
        taxonomy_basis_note = (
            "all labels certified=False; available_at from statutory deadline / annual-report visible proxy; "
            "L selects latest label per taxonomy (latest-restated), NOT as-of historical membership"
        )
        membership_selection = (
            "L latest-restated: per-stock latest label for this taxonomy with no cutoff "
            "(max report_date, available_at, evidence_id); NOT as-of historical membership"
        )
        taxonomy_switch_note = TAXONOMY_SWITCH_NOTE
    taxonomy_basis = {
        "by_target_year": taxonomy_by_year,
        "as_of_by_target_year": as_of_text,
        "rule": "as_of year <= 2024 → csrc_2012 (L1); as_of year >= 2025 → capco_association (L1)",
        "certified": False,
        "pit_verified": False,
        "panel_mode": panel_mode,
        "membership": membership,
        "selection": membership_selection,
        "note": taxonomy_basis_note,
    }
    provenance = {
        "kind": "industry_history_build",
        "builder": "scripts/industry_screen.py --build",
        "built_at": built_at,
        "build_seconds": round(time.time() - t0, 1),
        "load_seconds": round(load_seconds, 1),
        "source": "backtest-db" if source == "db" else "staging",
        "source_detail": data_source,
        "data_snapshot_hash": next(iter(snapshot_hashes)) if snapshot_hashes else None,
        "snapshot_manifest": snapshot_manifest,
        "staging_warnings": staging_warnings,
        "source_manifest": staging_manifest,
        "membership": {
            "requested": membership,
            "panel_mode": panel_mode,
            "selection": membership_selection,
        },
        "engine": {
            "engine_version": ENGINE_VERSION,
            "panel_formula_version": PANEL_FORMULA_VERSION,
            "definition_template": str(L_DEFINITION_TEMPLATE.relative_to(ROOT)),
            "guard": guard,
            "panel_mode": panel_mode_text,
            "annual_metric_value_policy": annual_policy_text,
            "hurdle": float(hurdle),
            "hurdle_basis": "after_tax",
            "lookback_years": lookback_years,
            "level": level,
            "mode": engine_mode_text,
            "extended_history_years": 10,
            "stock_lookback_years": history_years,
        },
        "extended_metrics": {
            "new_metric_count": len(METRIC_NAMES) - len(LEGACY_METRIC_NAMES),
            "new_metric_names": list(METRIC_NAMES[len(LEGACY_METRIC_NAMES):]),
            "history_window_default": (
                "date_from = min_as_of - max(lookback_years,10)*366 - 30 days; "
                "date_to = max_as_of"
            ),
            "history_insufficient_reason": "history_before_loaded_window",
            "returns_policy": {
                "rights_policy": "decline",
                "suspension_action_policy": "bridge_to_next_tradable_bar",
                "bridge_suspended_day_events": True,
            },
            "ttm_guard": (
                "quarterly_report only; pit_candidate_usable + annual_l_latest_allowed "
                "(original-first single predicate, also used for annual L reads); "
                "A cutoff / L no cutoff latest"
            ),
        },
        "taxonomy_basis": taxonomy_basis,
        "run_artifacts": run_artifacts,
        "row_counts": snapshot_manifest.get("counts") or {},
        "old_artifact_note": OLD_POLLUTED_ARTIFACT_NOTE,
    }
    if source == "db":
        try:
            src_sources = staging_manifest.get("sources") or {}
            provenance["db_layout"] = src_sources.get("layout")
            provenance["db_imported_at"] = src_sources.get("imported_at") or (
                (src_sources.get("db") or {}).get("imported_at")
                if isinstance(src_sources.get("db"), dict) else None
            )
        except AttributeError:
            pass
    if panel_mode == "A":
        artifact_id = (
            f"industry_history_{target_years[0]}_{target_years[-1]}_A_asof_uncertified_approx_{source}"
        )
    else:
        artifact_id = (
            f"industry_history_{target_years[0]}_{target_years[-1]}_L_research_approx_{source}"
        )
    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "industry_history",
        "artifact_id": artifact_id,
        "generated_at": built_at,
        "trust": _default_trust(),
        "scope": {
            "target_years": target_years,
            "as_of_by_target_year": as_of_text,
            "taxonomy_by_target_year": taxonomy_by_year,
            "level": level,
            "lookback_years": lookback_years,
            "hurdle": float(hurdle),
            "hurdle_basis": "after_tax",
            "mode": panel_mode,
            "membership": membership,
            "panel_formula_version": PANEL_FORMULA_VERSION,
            "metric_count": len(METRIC_NAMES),
            "extended_history_years": 10,
            "taxonomy_switch_note": taxonomy_switch_note,
            "old_artifact_note": OLD_POLLUTED_ARTIFACT_NOTE,
        },
        "metrics_catalog": {m: dict(meta) for m, meta in METRIC_CATALOG.items()},
        "years": year_objects,
        "not_covered": _not_covered_for_membership(membership),
        "limitations": _limitations_for_membership(membership),
        "provenance": provenance,
    }
    coverage = _compute_coverage(artifact, METRIC_CATALOG)
    artifact["coverage"] = coverage
    # 自检：写入前必须通过 CLI 自己的 schema/信任校验
    validate_artifact(artifact)
    if write_csv or csv_path is not None:
        csv_file = Path(csv_path).expanduser() if csv_path else output_path.with_suffix(".csv")
        csv_written = _write_csv(artifact, csv_file)
        artifact["csv"] = {
            "path": os.path.relpath(csv_file, output_path.parent),
            "rows": csv_written,
            "encoding": "utf-8-sig",
            "note": "空字符串=null（原因见 null_reasons 列）；比率列为小数",
        }
        # csv 元数据写入后再自检一次，确保最终落盘文件与校验对象一致
        validate_artifact(artifact)
    _write_json(output_path, artifact)
    ok_cells = coverage["cells_ok"]
    total_cells = coverage["n_cells"]
    summary = {
        "mode": "build",
        "trust_banner": TRUST_BANNER,
        "trust": _default_trust(),
        "artifact": _artifact_meta(artifact, output_path),
        "source": provenance["source"],
        "membership": membership,
        "panel_mode": panel_mode,
        "data_snapshot_hash": provenance["data_snapshot_hash"],
        "target_years": target_years,
        "as_of_by_target_year": as_of_text,
        "taxonomy_by_target_year": taxonomy_by_year,
        "n_industries_by_year": {yk: len(year_objects[yk]["industries"]) for yk in year_objects},
        "cells_ok": ok_cells,
        "cells_total": total_cells,
        "cells_ok_rate": coverage["cells_ok_rate"],
        "coverage_by_year": coverage["by_year"],
        "coverage_by_metric": coverage["by_metric"],
        "load_seconds": provenance["load_seconds"],
        "build_seconds": provenance["build_seconds"],
        "runs_dir": str(runs_root),
        "run_artifacts": run_artifacts,
        "csv": artifact.get("csv"),
    }
    log(
        f"artifact written: {output_path} ({output_path.stat().st_size if output_path.exists() else 0} bytes); "
        f"cells_ok={ok_cells}/{total_cells} ({coverage['cells_ok_rate']}); build_seconds={summary['build_seconds']}"
    )
    return summary


def _build_summary_lines(summary: dict[str, Any]) -> list[str]:
    """构建结束后的文本汇总（coverage_by_year 字段名对齐：ok/cells，不是 ok_cells）。"""
    lines = [
        TRUST_BANNER,
        f"artifact: {summary['artifact']['path']}  ({summary['build_seconds']}s, source={summary['source']})",
        f"mode: {summary.get('panel_mode', 'L')}（membership={summary.get('membership', 'latest')}）",
        f"snapshot_hash: {summary['data_snapshot_hash']}",
        f"目标年: {summary['target_years']}；行业数/年: {summary['n_industries_by_year']}",
        f"指标格 ok: {summary['cells_ok']}/{summary['cells_total']} ({summary['cells_ok_rate']})",
        "按年 ok: " + ", ".join(
            f"{k}={v['ok']}/{v['cells']}" for k, v in summary["coverage_by_year"].items()
        ),
    ]
    if summary.get("csv"):
        lines.append(f"CSV: {summary['csv']['path']} ({summary['csv']['rows']} 行)")
    lines.append(f"runs: {summary['runs_dir']}")
    return lines


def _run_build_cli(args: Any) -> int:
    years = _parse_years(args.years)
    summary = build_history(
        source=args.source,
        db_path=args.db_path,
        staging_dir=args.staging_dir,
        output=args.output,
        years=years,
        hurdle=args.hurdle,
        lookback_years=args.lookback_years,
        level=args.level,
        membership=args.membership,
        date_from=args.date_from,
        date_to=args.date_to,
        runs_dir=args.runs_dir,
        write_csv=bool(args.write_csv),
        csv_path=args.csv_path,
        verbose=True,
    )
    if args.json:
        print(json.dumps({
            "schema_version": "industry_screen_build_v1",
            "trust_banner": TRUST_BANNER,
            **summary,
        }, ensure_ascii=False, indent=2))
    else:
        print()
        print("\n".join(_build_summary_lines(summary)))
    return 0


# ── CLI ───────────────────────────────────────────────────────────────────


EPILOG = """\
示例:
  python scripts/industry_screen.py
  python scripts/industry_screen.py --year 2024
  python scripts/industry_screen.py --as-of 2025-05-06 --json
  python scripts/industry_screen.py --metric roic_nopat_median --min 0.10
  python scripts/industry_screen.py --metric roic_nopat_median --min 0.10 --max 0.30 --year 2024 --top 10
  python scripts/industry_screen.py --metric capex_to_ocf --max 0.30 --year 2024
  python scripts/industry_screen.py --industry 制造业
  python scripts/industry_screen.py --industry C --metric roic_nopat_median
  python scripts/industry_screen.py --build --source db --write-csv   # 默认 asof=A（逐期 as-of 未认证近似）；只读 DB，不写 DB
  python scripts/industry_screen.py --build --membership latest --source db   # 旧 L（latest-restated），默认写旧 artifact 路径

说明:
  * --year 是目标财年 target_year（2018–2024）；as-of = 目标年+1 的 5 月 6 日（--as-of 2025-05-06 对应 --year 2024）。
  * --membership asof（默认）= mode A：逐期 as-of 动态行业成员（available_at <= as_of 15:00 的最新可得标签），
    未认证近似、非 PIT 认证、backtest_eligible=false；默认 artifact industry_history_asof.json。
  * --membership latest = 旧 mode L：每 taxonomy 最新标签回填（latest-restated），未给 --output 时仍写旧 L artifact 路径。
  * 默认 --artifact 读 A artifact；旧 L artifact 用 --artifact 指定仍可读取。
  * --metric 不给 --year 时跨全部年份筛选；--top 不给 --year 时默认最新目标年（结果里 year_selection=latest_year_default）。
  * --min/--max 只过滤有值单元；null 不参与比较、不当作 0；阈值排除的 null 行数在结果中披露。
  * ratio 均为小数（0.10=10%）；缺数显示 null+原因（--year 表下方列空值原因；--json 每个 cell 带 null_reason）。
  * 所有输出带信任横幅；artifact 若声称官方认证/PIT/可回测/alpha 或状态矛盾，直接拒绝 exit 2。
  * 新构建 25 指标（旧 16 + 新 9）；未覆盖只剩全行业市场份额（规上工业/普查年口径不能构成全行业分母）；
    见总览 not_covered。5/10 年个股收益、10 年日频估值、10 年龙头/利润波动、TTM 均为研究用近似，不编造、不填 0。
"""


class _TrustBannerArgumentParser(argparse.ArgumentParser):
    """argparse 自带错误（未知参数/choices 非法等）也先打印信任横幅。"""

    def error(self, message: str) -> None:
        print(TRUST_BANNER, file=sys.stderr)
        super().error(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _TrustBannerArgumentParser(
        prog="industry_screen.py",
        description=(
            f"{TRUST_BANNER}。\n"
            "行业历史量化指标 + 行业筛选（D5/D7 研究用近似；非官方认证 PIT）。"
            "读 industry_history_v1 artifact；--build 只读 DB/staging 重算并写 planning artifact，不写 DB。"
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    query = parser.add_argument_group("查询/筛选（读 artifact）")
    query.add_argument("--artifact", default=None, help="industry_history_v1 artifact 路径（默认 planning/2026-12-29-full-completion/industry/industry_history_asof.json；旧 16 指标 A/L 可用 --artifact 指定）")
    query.add_argument("--year", default=None, help="目标财年（target_year，2018–2024）；as-of = 次年 5 月 6 日")
    query.add_argument("--as-of", dest="as_of", default=None, help="as-of 日期（如 2025-05-06），映射到对应目标年")
    query.add_argument("--metric", default=None, help="指标名（artifact 自带 catalog 之一；新构建 25 个；见 --list-metrics）")
    query.add_argument("--min", dest="min_value", type=float, default=None, help="指标下限（含）；只对有值单元生效，null 不参与")
    query.add_argument("--max", dest="max_value", type=float, default=None, help="指标上限（含）；只对有值单元生效，null 不参与")
    query.add_argument("--industry", default=None, help="行业代码（如 C）或名称（如 制造业、唯一子串；多匹配会报错并列候选）")
    query.add_argument("--top", type=int, default=None, help="按 --metric 排序取前 N 名（需 --metric；不给 --year 时默认最新目标年）")
    query.add_argument("--ascending", action="store_true", help="反向排名（取 bottom：higher_better 低→高、lower_better 高→低；仅 --metric 或 --top）")
    query.add_argument("--json", action="store_true", help="结构化 JSON 输出（同样带 trust_banner/trust）")
    query.add_argument("--list-metrics", action="store_true", help="列出 artifact 指标目录及其口径/单位/方向（旧 16 / 新 25）")
    query.add_argument("--list-years", action="store_true", help="列出 artifact 中的目标年/as-of/taxonomy/mode")
    build = parser.add_argument_group("重算 artifact（--build；只读 DB/staging，不写 DB）")
    build.add_argument("--build", action="store_true", help="运行 industry_panel 逐期重算并写 artifact（默认 A；不写正式库）")
    build.add_argument("--membership", choices=("asof", "latest"), default="asof", help="--build 行业成员口径：asof（默认，mode A 逐期 as-of 未认证近似）| latest（旧 mode L latest-restated）；仅 --build 使用")
    build.add_argument("--source", choices=("db", "staging"), default="db", help="--build 数据源（默认 db：正式库 backtest schema 只读；staging=parquet）")
    build.add_argument("--db-path", default=None, help="--build --source db 的 DuckDB 路径（默认正式库 data/valuedashboard.duckdb）")
    build.add_argument("--staging-dir", default=None, help="--build --source staging 的 staging 目录（默认最新 sina6-terminals staging）")
    build.add_argument("--output", default=None, help="--build 输出 artifact JSON 路径（默认 asof → planning/2026-12-29-full-completion/industry/industry_history_asof.json；latest → 旧 planning/2026-12-18-backtest-delivery/industry/industry_history.json）")
    build.add_argument("--years", default=None, help="--build 目标年（默认 2018-2024；支持 2018-2024 或逗号列表）")
    build.add_argument("--hurdle", type=float, default=0.10, help="--build ROIC hurdle（默认 0.10，即 10%%；after_tax）")
    build.add_argument("--lookback-years", type=int, default=5, help="--build 5 年窗口长度（默认 5）")
    build.add_argument("--level", choices=("L1",), default="L1", help="--build 行业层级（目前只支持 L1）")
    build.add_argument("--date-from", default=None, help="--build 价格加载起始日（默认 = min(as_of) - max(lookback,10)*366 - 30 天；10y 指标需回溯 10 年）")
    build.add_argument("--date-to", default=None, help="--build 价格加载截止日（默认 = max(as_of)）")
    build.add_argument("--runs-dir", default=None, help="--build 全量 run 记录目录（默认 <output 目录>/runs）")
    build.add_argument("--write-csv", action="store_true", help="--build 同时写 CSV（默认 <output>.csv，utf-8-sig）")
    build.add_argument("--csv-path", default=None, help="--build CSV 路径（隐含写 CSV）")
    return parser


def _dispatch_query(
    artifact: dict[str, Any], artifact_path: str | Path, args: Any
) -> dict[str, Any]:
    has_selector = any([
        args.year is not None, args.as_of is not None, args.metric is not None,
        args.industry is not None, args.top is not None,
        args.min_value is not None, args.max_value is not None, args.ascending,
    ])
    if args.list_metrics or args.list_years:
        if has_selector:
            raise ScreenError("--list-metrics/--list-years 不能与筛选参数混用；先看目录再另起查询")
        rows = []
        for yk in _sorted_year_keys(artifact):
            yobj = artifact["years"][yk]
            rows.append({
                "target_year": int(yk), "as_of": yobj.get("as_of"),
                "taxonomy": yobj.get("taxonomy"), "mode": yobj.get("mode"),
                "verdict": yobj.get("verdict"),
                "n_industries": len(yobj["industries"]),
            })
        return {
            "mode": "catalog",
            "trust_banner": TRUST_BANNER,
            "metrics_catalog": artifact["metrics_catalog"],
            "years": rows,
        }
    # 参数合法性（在加载 artifact 之后、查询之前）
    if args.min_value is not None or args.max_value is not None:
        if args.metric is None:
            raise ScreenError("--min/--max 需要配合 --metric（阈值只作用于一个指标）")
        for flag, value in (("--min", args.min_value), ("--max", args.max_value)):
            if value is not None and not math.isfinite(value):
                raise ScreenError(f"{flag} 必须是有限数值，得到 {value!r}")
        if (
            args.min_value is not None and args.max_value is not None
            and args.min_value > args.max_value
        ):
            raise ScreenError(
                f"--min {args.min_value} 大于 --max {args.max_value}，区间为空；请调整阈值"
            )
    if args.top is not None:
        if args.metric is None:
            raise ScreenError("--top 需要同时指定 --metric（按该指标数值排序）")
        if args.top <= 0:
            raise ScreenError(f"--top 必须是正整数，得到 {args.top}")
        if args.industry is not None:
            raise ScreenError("--top 不能与 --industry 同时使用（排名是年度/跨年行业列表，不是单行业历史）")
    if args.ascending and args.metric is None:
        raise ScreenError("--ascending 仅用于 --metric 排序或 --top（需配合 --metric）")
    if args.metric is not None:
        _require_metric(artifact, args.metric)
    year_key = (
        _resolve_year(artifact, args.year, args.as_of)
        if (args.year is not None or args.as_of is not None) else None
    )
    code = _resolve_industry(artifact, args.industry) if args.industry is not None else None
    if args.top is not None and args.metric is not None:
        return query_top(
            artifact, metric=args.metric, min_value=args.min_value, max_value=args.max_value,
            year_key=year_key, n=args.top, ascending=bool(args.ascending),
        )
    if args.metric is not None and code is not None:
        return query_industry(
            artifact, code=code, year_key=year_key, metric=args.metric,
            min_value=args.min_value, max_value=args.max_value, ascending=bool(args.ascending),
        )
    if args.metric is not None:
        return query_metric(
            artifact, metric=args.metric, min_value=args.min_value, max_value=args.max_value,
            year_key=year_key, industry_code=code, ascending=bool(args.ascending),
        )
    if code is not None:
        return query_industry(
            artifact, code=code, year_key=year_key, metric=None,
            min_value=args.min_value, max_value=args.max_value, ascending=bool(args.ascending),
        )
    if year_key is not None:
        return query_year(artifact, year_key)
    return query_overview(artifact, artifact_path)


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台可能是 GBK/cp936：仅把无法编码字符替换为 ?，避免中文正常输出却因单个符号崩溃。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with suppress(OSError, ValueError):
                reconfigure(errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.build:
            query_flags = [
                args.year, args.as_of, args.metric, args.industry, args.top,
                args.min_value, args.max_value, args.artifact,
            ]
            if any(v is not None for v in query_flags) or args.ascending or args.list_metrics or args.list_years:
                raise ScreenError("--build 不能与查询/筛选参数混用；查询请去掉 --build（读已有 artifact）")
            return _run_build_cli(args)
        if args.membership != "asof":
            raise ScreenError(
                "--membership 仅用于 --build（asof|latest）；查询请去掉 --membership，"
                "artifact 的 mode 已写入 artifact 本身"
            )
        artifact_path = (
            Path(args.artifact).expanduser() if args.artifact else DEFAULT_ARTIFACT
        )
        artifact = load_artifact(artifact_path)
        result = _dispatch_query(artifact, artifact_path, args)
        if args.json:
            payload = {
                "schema_version": QUERY_SCHEMA_VERSION,
                "trust_banner": TRUST_BANNER,
                "trust": dict(artifact["trust"]),
                "artifact": _artifact_meta(artifact, artifact_path),
                **result,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            mode = result.get("mode")
            if mode == "overview":
                lines = render_overview(artifact, artifact_path, result)
            elif mode == "catalog":
                lines = render_catalog(result)
            elif mode == "year":
                lines = render_year(artifact, result)
            elif mode == "metric":
                lines = render_metric(result)
            elif mode == "top":
                lines = render_top(result)
            elif mode == "industry":
                lines = render_industry(result)
            else:
                raise ScreenError(f"内部错误：未知输出模式 {mode!r}")
            print("\n".join(lines))
        return 0
    except ScreenError as exc:
        print(TRUST_BANNER, file=sys.stderr)
        print(f"ERROR: {exc}", file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps({
                "schema_version": "industry_screen_error_v1",
                "trust_banner": TRUST_BANNER,
                "trust": _default_trust(),
                "error": str(exc),
                "exit_code": 2,
            }, ensure_ascii=False, indent=2))
        return 2
    except KeyboardInterrupt:
        print("ERROR: 已中断（KeyboardInterrupt）", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
