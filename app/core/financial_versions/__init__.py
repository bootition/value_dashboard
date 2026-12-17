"""字段级财报版本仓（schema v51）—— 只追加的版本事实 + PIT / as-of 查询。

设计依据：``docs/reports/213`` §3（AlphaPilot 真实更正样本的两条版本）、
``docs/reports/211`` §3.2（字段级版本模型）。约束：AGENTS W8 / R1 / R5；v50 起
DuckDB **不建二级索引**（见 ``app/core/storage/schema.py`` 的 v50 段注释）。

两套口径，绝不混用
------------------
* ``latest_versions()``：当前已知最新（不限制 ``available_at``）——「当前视图」；
* ``as_of_versions(cutoff)``：只取 ``available_at <= cutoff`` 的版本，再按字段
  选最新——回测/历史决策只能用这个。

不变式
------
1. 版本表只追加，不删旧值；同一 (股票, 报表, 报告期, 口径, 字段) 可以有多个版本
   （原公告 + 更正），不同字段各自独立。主键是内容指纹 ``version_key``，**不是**
   ``(stock_code, report_date)``。
2. ``version_key`` 是业务内容指纹：同一公告 + 同一字段 + 同一值重复导入得到同一个
   key，因此幂等且不产生重复业务版本；同一公告同字段不同值会得到不同 key（可发现
   上游冲突），来源不同但公告/字段/值相同的结果仍是同一个业务版本。
3. ``available_at``（市场可见时间，北京时间 naive TIMESTAMP）与 ``ingested_at``
   （系统首次导入时间，仅审计）分开存；``fetch_time`` 不是公开时间。
4. 公告只给日期时**不假设公告日可用**：可见时间取「公告日后的下一个交易日 00:00」，
   并标 ``available_precision='date_only_conservative'``；没有交易日历就抛错，绝不
   用自然日或公告日 00:00 顶替。
5. 既有三张表（``income_statement`` / ``balance_sheet`` / ``cash_flow``）保持原样作为
   最新值投影：``record_versions`` 只写版本仓、默认不碰三表；需要把最新版本投影回
   三表时显式调用 ``apply_current_projection``（只 UPDATE 目标字段，不删行、不动
   其他列/其他行）。
"""

from __future__ import annotations

from app.core.financial_versions.models import (
    DEFAULT_STATEMENT_SCOPE,
    EVENT_TABLE,
    PRECISION_DATE_ONLY_CONSERVATIVE,
    PRECISION_DATETIME,
    REVISION_EVENT_KINDS,
    REVISION_KINDS,
    STATEMENTS,
    VERSION_TABLE,
    FinancialVersionInput,
    FinancialVersionRecord,
    ProjectionResult,
    ResolvedFinancialVersion,
    RevisionEventRecord,
    VersionImportResult,
    build_version_key,
    canonicalize_value,
    next_trading_day,
    normalize_cutoff,
    normalize_stock_code,
    resolve_availability,
    resolve_version,
)
from app.core.financial_versions.repository import (
    apply_current_projection,
    as_of_versions,
    get_field_history,
    latest_versions,
    list_revision_events,
    record_versions,
    record_versions_in_connection,
)

__all__ = [
    "DEFAULT_STATEMENT_SCOPE",
    "EVENT_TABLE",
    "PRECISION_DATE_ONLY_CONSERVATIVE",
    "PRECISION_DATETIME",
    "REVISION_EVENT_KINDS",
    "REVISION_KINDS",
    "STATEMENTS",
    "VERSION_TABLE",
    "FinancialVersionInput",
    "FinancialVersionRecord",
    "ProjectionResult",
    "ResolvedFinancialVersion",
    "RevisionEventRecord",
    "VersionImportResult",
    "apply_current_projection",
    "as_of_versions",
    "build_version_key",
    "canonicalize_value",
    "get_field_history",
    "latest_versions",
    "list_revision_events",
    "next_trading_day",
    "normalize_cutoff",
    "normalize_stock_code",
    "record_versions",
    "record_versions_in_connection",
    "resolve_availability",
    "resolve_version",
]
