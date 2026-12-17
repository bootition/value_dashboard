"""公告域的两件纯事情：**标题分类**（PRD §7.7）与**公告步骤入册**（reports/117/118）。

## 为什么单独一个模块（依据 S15，reports/140 §2.5 拆分第 6 块）

* `classify_announcement` 是"哪些公告值得触发财务刷新"的唯一判据，被
  `app/web/api/research.py`（只 import、不改）与 `update.py` 的公告检查
  共用；关键词表 `ANNOUNCEMENT_*` 一旦被抄出第二份，两边口径就会漂。
* `announcement_step_result` 把一次公告检查报告翻成**诚实的**
  `steps.announcements`：2026-11-12 P1 之前它只在 `blocked` 分支被调用，
  于是当天的截断/失败在 job_logs 里完全不可见；现在无论
  available/partial/unavailable/truncated 都入册，截断是 `partial` + reason，
  不升级成 ERROR。

两者都是无状态纯函数（不碰存储、不持实例、不看时钟），所以整块平移；
`update.py` 里只留导入别名（既有模式，同 `_NON_RETRYABLE_ERROR_KINDS`），
并且仍以**同名入参**注入 `update_parts/flow.py` 的主流程 —— 步骤清单与
状态口径因此还是同一份实现。

本包铁律：**禁止** `from app.core.update import ...`（会成循环依赖）。
本模块不 import 任何 `app.*`。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

# ─── 公告分类（PRD §7.7）───────────────────────────────────────────
# 只有定期报告/业绩预告/业绩快报类公告触发财务刷新；
# 其他公告只登记入册，不进入财务刷新队列。

ANNOUNCEMENT_FINANCIAL_KEYWORDS: tuple[str, ...] = (
    "年度报告", "半年度报告", "半年报", "一季报", "第一季度报告",
    "三季报", "第三季度报告", "业绩预告", "业绩快报",
)
# 财务公告按 CNINFO 类别精确查询，避免全市场全文列表翻页被噪声淹没。
# 顺序即查询顺序：当前处于中报季，半年报优先。
ANNOUNCEMENT_FINANCIAL_CATEGORIES: tuple[str, ...] = (
    "semi_annual", "q1", "q3", "annual",
)
ANNOUNCEMENT_DIVIDEND_CATEGORY = "dividend"
ANNOUNCEMENT_CHECK_CURSOR_KEY = "announcement_check_cursor"
ANNOUNCEMENT_DIVIDEND_KEYWORDS: tuple[str, ...] = (
    "权益分派", "分红", "除权除息", "利润分配",
)
# 定期报告的更正/修订/补充：必须走 restatement 刷新（同报告期也要重取并比对）。
ANNOUNCEMENT_RESTATEMENT_KEYWORDS: tuple[str, ...] = ("更正", "修订", "补充")
#: 源仍返回旧值/同值时，最多核验几轮；到点转"有限核验终态"，不再重试也不标 seen。
RESTATEMENT_MAX_VERIFY_ATTEMPTS = 5

#: 定期报告标题 → 目标报告期（月, 日）。更正公告必须按目标期收敛，绝不能拿
#: 全历史逐期 diff 把"本地 NULL → 源有值"的历史缺口当成更正。
_ANNOUNCEMENT_PERIOD_RE = re.compile(
    r"(?P<year>(?:19|20)\d{2})\s*年?\s*(?P<period>"
    r"半年度报告|半年报|中期报告|第一季度报告|一季度报告|一季报|"
    r"第三季度报告|三季度报告|三季报|年度报告)"
)
_ANNOUNCEMENT_PERIOD_MD: dict[str, tuple[int, int]] = {
    "半年度报告": (6, 30), "半年报": (6, 30), "中期报告": (6, 30),
    "第一季度报告": (3, 31), "一季度报告": (3, 31), "一季报": (3, 31),
    "第三季度报告": (9, 30), "三季度报告": (9, 30), "三季报": (9, 30),
    "年度报告": (12, 31),
}
_ANNOUNCEMENT_CATEGORY_MD: dict[str, tuple[int, int]] = {
    "semi_annual": (6, 30), "q1": (3, 31), "q3": (9, 30), "annual": (12, 31),
}


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def parse_announcement_report_period(
    title: str | None,
    *,
    announcement_date: Any = None,
    announcement_category: str | None = None,
) -> tuple[date | None, bool]:
    """解析更正公告指向的报告期 → ``(target_report_date, ambiguous)``。

    * 标题里只有一个明确期间（如「2026年第三季度报告（更正后）」）→ 2026-09-30；
    * 标题同时点出多个不同期间（如「2021-2025年度报告」）→ ``(None, True)``，
      调用方必须保守跳过，不得靠全历史 diff 猜；
    * 标题没有期间 → 可回退到 `_announcement_category` + announcement_date 推年份；
      仍推不出则 ``(None, False)``，调用方按"只比较本地非 NULL 旧值"的保守模式。
    """
    matches: set[date] = set()
    for match in _ANNOUNCEMENT_PERIOD_RE.finditer(str(title or "")):
        month, day = _ANNOUNCEMENT_PERIOD_MD[match.group("period")]
        try:
            matches.add(date(int(match.group("year")), month, day))
        except ValueError:
            continue
    if len(matches) == 1:
        return matches.pop(), False
    if len(matches) > 1:
        return None, True
    category = str(announcement_category or "").strip()
    announced = _as_date(announcement_date)
    if category in _ANNOUNCEMENT_CATEGORY_MD and announced is not None:
        month, day = _ANNOUNCEMENT_CATEGORY_MD[category]
        year = announced.year
        if category == "annual" and announced.month <= 6:
            year -= 1
        try:
            return date(year, month, day), False
        except ValueError:
            return None, False
    return None, False


def classify_announcement(title: str | None) -> str:
    """按公告标题分类：financial（触发财务刷新）| dividend（分红除权）| other（只登记）"""
    if not title:
        return "other"
    if any(kw in title for kw in ANNOUNCEMENT_FINANCIAL_KEYWORDS):
        return "financial"
    if any(kw in title for kw in ANNOUNCEMENT_DIVIDEND_KEYWORDS):
        return "dividend"
    return "other"


def is_restatement_announcement(item: dict[str, Any] | None) -> bool:
    """是否"已披露定期报告的更正/修订/补充"公告。

    判据 = 财务类定期报告 + 标题含更正/修订/补充；pending 重试项没有原标题时
    用 retry_list.extra_json 里持久化的 ``restatement`` 标记兜底。
    """
    if not isinstance(item, dict):
        return False
    if item.get("restatement") is True or item.get("_restatement") is True:
        return True
    title = str(item.get("title") or "")
    if not any(keyword in title for keyword in ANNOUNCEMENT_RESTATEMENT_KEYWORDS):
        return False
    if classify_announcement(title) == "financial":
        return True
    return str(item.get("_announcement_category") or "") in ANNOUNCEMENT_FINANCIAL_CATEGORIES


def pending_announcement_items(sqlite: Any) -> list[dict[str, Any]]:
    """从 retry_list 构造"财务公告待刷新"标记（实现原在 update.py）。

    终态（``restatement_terminal``）行不再返回：核验已关闭，不得再自动重试。
    返回项带 ``restatement`` / ``attempts``，供 flow 恢复通知类型与核验轮次。
    """
    try:
        rows = sqlite.query(
            "SELECT stock_code, extra_json FROM retry_list "
            "WHERE data_type = 'announcements'"
        )
    except Exception:
        return []
    items: list[dict[str, Any]] = []
    for row in rows or []:
        code = str(row.get("stock_code") or "").strip()
        if not code:
            continue
        try:
            payload = json.loads(row.get("extra_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("restatement_terminal"):
            continue
        ids = [str(item) for item in (payload.get("announcement_ids") or [])]
        if not ids:
            ids = [f"pending-{code}"]
        try:
            attempts = int(payload.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        for announcement_id in ids:
            items.append({
                "stock_code": code,
                "announcement_id": announcement_id,
                "title": "pending financial announcement",
                "announcement_time": "",
                "restatement": bool(payload.get("restatement")),
                "attempts": attempts,
                "announcement_date": payload.get("announcement_date"),
                "announcement_title": payload.get("announcement_title"),
                "target_report_date": payload.get("target_report_date"),
                "period_ambiguous": bool(payload.get("period_ambiguous")),
            })
    return items


def terminal_announcement_ids(sqlite: Any) -> set[str]:
    """已转"有限核验终态"的更正公告 ID：公告发现阶段要用它们排除重新入队。"""
    try:
        rows = sqlite.query(
            "SELECT extra_json FROM retry_list WHERE data_type = 'announcements'"
        )
    except Exception:
        return set()
    terminal: set[str] = set()
    for row in rows or []:
        try:
            payload = json.loads(row.get("extra_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict) or not payload.get("restatement_terminal"):
            continue
        terminal.update(str(item) for item in (payload.get("announcement_ids") or []))
    return terminal


def announcement_step_result(check: dict[str, Any] | None) -> dict[str, Any]:
    """Turn an announcement check report into a truthful ``steps.announcements``.

    2026-11-12 P1：``report_step("announcements", ...)`` 原先只在
    ``check_report["blocked"]`` 分支调用，于是当天两轮的公告截断/失败在
    job_logs 里完全不可见。现在无论 available/partial/unavailable/truncated
    都入册；截断是 ``partial`` + reason，不升级成 ERROR。
    """
    if not isinstance(check, dict):
        return {"status": "skipped", "reason": "announcements_not_checked"}
    raw_status = str(check.get("status") or "partial")
    truncated = bool(check.get("truncated"))
    errors = [str(error) for error in check.get("errors") or []]
    warnings = [str(warning) for warning in check.get("warnings") or []]
    if raw_status in {"deferred", "skipped"}:
        status = "skipped"
    elif raw_status in {"unavailable", "failed", "error"}:
        status = "failed"
    elif truncated or errors or raw_status == "partial":
        status = "partial"
    elif raw_status in {"available", "success", "ok"}:
        status = "success"
    else:
        status = "partial"
    reason = check.get("reason")
    if not reason and status == "partial":
        reason = "announcements_truncated" if truncated else "announcements_partial"
    if not reason and status == "failed":
        reason = "announcement_source_unavailable"
    return {
        "status": status,
        "reason": reason,
        "checked_remote": bool(check.get("checked_remote")),
        "truncated": truncated,
        "truncated_categories": list(check.get("truncated_categories") or []),
        "affected_count": len(check.get("affected_stock_codes") or []),
        "new_announcement_count": sum(
            len(items) for items in (check.get("all_new_announcements") or {}).values()
        ),
        "errors": errors[:5],
        "warnings": warnings[:5],
    }
