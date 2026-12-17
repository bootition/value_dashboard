"""CNINFO 2006–2026 全市场历史公告时间底账采集器（只写 staging，不写正式库）。

目标
----
为 10–20 年 first-announcement / PIT 时间与更正事件认证提供**官方原始公告底账**：
按年/按日期窗扫描 CNINFO 全市场公告，保留
``announcementId / secCode / title / announcementTime(UTC) / adjunctUrl / orgId /
announcementType / query category / searchkey`` 等字段与每页原始响应归档 hash。

口径（写死）
------------
1. 全市场查询 ``stock=""``，``column="sse"``（实测 sse/szse 返回同一全市场；仍需给值）。
2. 四类定期报告 category：``category_ndbg_szsh``（年报）、``category_bndbg_szsh``
   （半年报）、``category_yjdbg_szsh``（一季报）、``category_sjdbg_szsh``（三季报）。
3. ``pageSize=30`` 为源硬上限；``pageNum>100`` 会重复第 1 页。单窗最多
   ``100 × 30 = 3000`` 条，超出必须把日期窗对半切分，直到每个叶子窗 ≤ 3000 条。
   **禁止**抓 pageNum>100；如单日仍 >3000（理论上可能，实测定期报告峰值日
   ≤1300），显式记错、不静默截断。
4. 更正/修订类：``searchkey`` 全市场标题检索。默认 ``core`` = 高信号词
   ``会计差错 / 追溯调整 / 前期差错 / 差错更正 / 更正`` + 报告修订窄词
   ``修订版 / 补充稿``；``full`` 另含宽词 ``修订 / 补充``（实测 2006–2026
   分别为 199,946 / 128,117 条，绝大部分与财报无关；仅按需开启）。
5. 归日**只按北京时间**：``announcementTime`` 是 UTC 毫秒；16:00 UTC → 北京次日。
   同时保留 UTC ISO 与毫秒原值，``announce_date`` 为北京自然日；空/非法时间
   不猜（``None``）。
6. 标题仅做**staging 提示分类**（``period_report`` / ``summary`` / ``english`` /
   ``period_excluded`` / ``correction_related`` / ``other``）；正期报告最终口径
   仍以 ``app/core/financial_report_dates.py::classify_period_report_title`` 为准。
   标题里的 ``<em>`` 高亮标签会清洗；原始响应归档保留原字节。
7. 每页原始响应写入 ``raw/<sha256>.json.gz``（hash 为未压缩字节）；每页请求
   checkpoint 落 ``cp/<task>.json``；每个任务完成后一次性写
   ``parts/<task>.jsonl``。中断后重跑自动复用已完成页面，不重复请求。
8. 最终导出：按 ``announcementId`` 去重 → ``announcements.jsonl`` /
   ``announcements.parquet`` / ``summary.json``；保留每个 ID 命中的
   ``query_keys/categories/searchkeys``，主行优先取定期报告类别。
9. 与现有 ``announcement_registry`` 对照只读 SQLite，不写库、不改 registry。

用法
----
>>> tasks = build_tasks(range(2006, 2027), profile="core")           # 纯规划
>>> collect_timeline(tasks, staging_dir, client=CNInfoClient(...), workers=2)
>>> aggregate_staging(staging_dir)
>>> compare_with_registry(staging_dir, sqlite_path, date(2026, 10, 1), date(2026, 10, 31))
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from app.core.adapters.cninfo_adapter import (
    CATEGORY_ANNUAL,
    CATEGORY_Q1,
    CATEGORY_Q3,
    CATEGORY_SEMI_ANNUAL,
)
from app.core.financial_period import CN_TZ
from app.core.financial_report_dates import (
    classify_period_report_title,
    normalize_text,
    select_period_report_announcements,
)

logger = logging.getLogger(__name__)

TIMELINE_VERSION = 1

CNINFO_SEARCH_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_PDF_BASE = "https://static.cninfo.com.cn"

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_DEFAULT_HEADERS = {
    "User-Agent": _DEFAULT_USER_AGENT,
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Content-Type": "application/x-www-form-urlencoded",
}

PAGE_SIZE = 30
MAX_PAGE_NUM = 100
MAX_RECORDS_PER_WINDOW = PAGE_SIZE * MAX_PAGE_NUM  # 3000

#: 四类定期报告：(label, CNINFO category)。顺序固定，导出时按此优先级归并。
PERIOD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("annual", CATEGORY_ANNUAL),
    ("semi_annual", CATEGORY_SEMI_ANNUAL),
    ("q1", CATEGORY_Q1),
    ("q3", CATEGORY_Q3),
)

#: 更正/修订类 searchkey 分组。宽词组默认不进 core，需 --profile full。
SEARCHKEY_GROUPS: dict[str, tuple[str, ...]] = {
    "correction": ("会计差错", "追溯调整", "前期差错", "差错更正", "更正"),
    "report_revision": ("修订版", "补充稿"),
    "broad": ("修订", "补充"),
}

#: profile → 搜索词组；periodic 只扫四类定期报告；core 含更正+报告修订窄词。
PROFILE_SEARCHKEY_GROUPS: dict[str, tuple[str, ...]] = {
    "periodic": (),
    "corrections": ("correction",),
    "core": ("correction", "report_revision"),
    "full": ("correction", "report_revision", "broad"),
}

_PROFILE_ALIASES = {
    "periodic": "periodic",
    "corrections": "corrections",
    "core": "core",
    "full": "full",
}
_PERIOD_PHRASE_YEAR_RE = {
    "annual": r"((?:19|20)\d{2})\s*年?[_\s]*(?:年度报告)",
    "semi_annual": r"((?:19|20)\d{2})\s*年?[_\s]*(?:半年度报告|中期报告)",
    "q1": r"((?:19|20)\d{2})\s*年?[_\s]*(?:第一季度报告|一季度报告)",
    "q3": r"((?:19|20)\d{2})\s*年?[_\s]*(?:第三季度报告|三季度报告|三季报)",
}
_PERIOD_LAST_DAY = {"annual": (12, 31), "semi_annual": (6, 30), "q1": (3, 31), "q3": (9, 30)}
_EXCLUDED_CORRECTION_TOKENS = ("更正", "差错", "追溯", "修订", "补充")


# ─────────────────────────────────────────────────────────────────────────────
# 数据结构
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TitleInfo:
    """staging 用的标题提示分类；不替代 FRD 的正式判定。"""

    kind: str
    period_type: str | None = None
    report_date: date | None = None
    is_summary: bool = False
    is_english: bool = False


@dataclass(frozen=True)
class TimelineTask:
    """一个采集任务：某年某定期报告类别，或某年某 searchkey。"""

    kind: str  # "periodic" | "searchkey"
    year: int
    label: str
    category: str = ""
    searchkey: str = ""

    @property
    def query_key(self) -> str:
        return f"{self.kind}:{self.label}:{self.year}"

    @property
    def slug(self) -> str:
        return re.sub(r'[\\/:*?"<>|]+', "_", self.query_key)

    @property
    def year_start(self) -> date:
        return date(self.year, 1, 1)

    @property
    def year_end(self) -> date:
        return date(self.year, 12, 31)


@dataclass(frozen=True)
class PageResult:
    """一页解析结果（纯内存）。"""

    raw_hash: str
    total: int
    page_rows: int
    rows: list[dict[str, Any]]


class TimelineFetchError(RuntimeError):
    """单页请求在重试后仍失败。"""


class TimelineCollectError(RuntimeError):
    """采集口径/结构错误（例如单窗或单日超过可抓上限）。"""


class _StopRequested(RuntimeError):
    """内部：达到 --max-requests / 收到停止信号。"""


# ─────────────────────────────────────────────────────────────────────────────
# 时间与标题（纯函数）
# ─────────────────────────────────────────────────────────────────────────────


def _parse_ms(value: object) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def announcement_utc(value: object) -> datetime | None:
    """CNINFO ``announcementTime``（UTC 毫秒）→ 带 UTC 时区的 datetime。"""
    ms = _parse_ms(value)
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def beijing_date_from_epoch_ms(value: object) -> date | None:
    """按北京时间自然日归日（16:00 UTC → 北京次日 00:00）。"""
    moment = announcement_utc(value)
    if moment is None:
        return None
    return moment.astimezone(CN_TZ).date()


def clean_title(value: object) -> str:
    """去 CNINFO 搜索高亮 ``<em>`` 标签并折叠空白。"""
    text = re.sub(r"</?em>", "", str(value or ""), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def infer_period_from_title(title: object) -> tuple[str | None, date | None]:
    """从标题推断报告期类型与报告期日；无年份/非报告短语 → ``(None, None)`` 或 ``(type, None)``。"""
    normalized = normalize_text(clean_title(title))
    if not normalized:
        return None, None
    if "半年度报告" in normalized or "中期报告" in normalized:
        period_type = "semi_annual"
    elif "年度报告" in normalized:
        period_type = "annual"
    elif "第三季度报告" in normalized or "三季度报告" in normalized or "三季报" in normalized:
        period_type = "q3"
    elif "第一季度报告" in normalized or "一季度报告" in normalized:
        period_type = "q1"
    else:
        return None, None
    match = re.search(_PERIOD_PHRASE_YEAR_RE[period_type], normalized)
    if not match:
        return period_type, None
    year = int(match.group(1))
    month, day = _PERIOD_LAST_DAY[period_type]
    try:
        return period_type, date(year, month, day)
    except ValueError:
        return period_type, None


def classify_title(title: object) -> TitleInfo:
    """staging 标题分类：报告类调用既有 ``classify_period_report_title`` 口径。"""
    raw = clean_title(title)
    normalized = normalize_text(raw)
    if not normalized:
        return TitleInfo(kind="empty_title")
    is_summary = "摘要" in normalized
    is_english = "英文" in normalized
    period_type, report_date = infer_period_from_title(raw)
    if is_summary:
        return TitleInfo("summary", period_type, report_date, is_summary=True, is_english=is_english)
    if is_english:
        return TitleInfo("english", period_type, report_date, is_summary=False, is_english=True)
    if period_type is not None and report_date is not None:
        ok, _reason = classify_period_report_title(raw, report_date)
        if ok:
            return TitleInfo("period_report", period_type, report_date)
        return TitleInfo("period_excluded", period_type, report_date)
    if any(token in normalized for token in _EXCLUDED_CORRECTION_TOKENS):
        return TitleInfo("correction_related", period_type, report_date)
    if period_type is not None:
        return TitleInfo("period_report_no_year", period_type, None)
    return TitleInfo("other")


# ─────────────────────────────────────────────────────────────────────────────
# 任务规划
# ─────────────────────────────────────────────────────────────────────────────


def build_tasks(
    years: Iterable[int],
    *,
    profile: str = "core",
    categories: Sequence[str] | None = None,
    searchkeys: Sequence[str] | None = None,
    year_order: str = "desc",
) -> list[TimelineTask]:
    """生成采集任务列表；默认每年：四类定期报告 → 更正/修订 searchkey。

    ``year_order="desc"`` 先做近年（中断时较新年度优先完成）；``"asc"`` 相反。
    ``categories``/``searchkeys`` 只在默认 profile 之上做额外收紧，不扩充 profile。
    """
    if profile not in _PROFILE_ALIASES:
        raise ValueError(f"unknown profile: {profile}")
    selected_years = sorted({int(year) for year in years}, reverse=(year_order == "desc"))
    allowed_categories = set(categories) if categories is not None else None
    allowed_searchkeys = set(searchkeys) if searchkeys is not None else None
    allowed_terms: list[str] = []
    for group in PROFILE_SEARCHKEY_GROUPS[profile]:
        for term in SEARCHKEY_GROUPS[group]:
            if term not in allowed_terms:
                allowed_terms.append(term)
    if allowed_searchkeys is not None:
        allowed_terms = [term for term in allowed_terms if term in allowed_searchkeys]
    tasks: list[TimelineTask] = []
    for year in selected_years:
        for label, category in PERIOD_CATEGORIES:
            if allowed_categories is not None and label not in allowed_categories:
                continue
            tasks.append(TimelineTask("periodic", year, label, category=category))
        for term in allowed_terms:
            tasks.append(TimelineTask("searchkey", year, term, searchkey=term))
    return tasks


def task_window(
    task: TimelineTask,
    date_start: date | None = None,
    date_end: date | None = None,
) -> tuple[date, date] | None:
    """任务日期窗：年度窗与可选全局日期范围取交集；空交集 → None。"""
    start = max(task.year_start, date_start) if date_start else task.year_start
    end = min(task.year_end, date_end) if date_end else task.year_end
    if start > end:
        return None
    return start, end


def _form(task: TimelineTask, start: date, end: date, page: int) -> dict[str, str]:
    form = {
        "pageNum": str(page),
        "pageSize": str(PAGE_SIZE),
        "column": "sse",
        "tabName": "fulltext",
        "stock": "",
        "category": task.category,
        "seDate": f"{start.isoformat()}~{end.isoformat()}",
        "isHLtitle": "true",
    }
    if task.kind == "searchkey":
        form["searchkey"] = task.searchkey
    return form


# ─────────────────────────────────────────────────────────────────────────────
# 原始归档与单页解析
# ─────────────────────────────────────────────────────────────────────────────


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _raw_path(staging_dir: Path, digest: str) -> Path:
    return staging_dir / "raw" / f"{digest}.json.gz"


def archive_raw(staging_dir: Path, raw_bytes: bytes) -> str:
    """按未压缩字节 hash 归档原始响应（gzip 存储）；同 hash 只写一次。"""
    digest = sha256_hex(raw_bytes)
    path = _raw_path(staging_dir, digest)
    if path.exists():
        return digest
    path.parent.mkdir(parents=True, exist_ok=True)
    compressed = gzip.compress(raw_bytes, compresslevel=6, mtime=0)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_bytes(compressed)
    os.replace(temp, path)
    return digest


def load_raw(staging_dir: Path, digest: str) -> bytes:
    """读回归档原始字节并校验 hash（损坏 → 报错，不静默）。"""
    raw = gzip.decompress(_raw_path(staging_dir, digest).read_bytes())
    if sha256_hex(raw) != digest:
        raise TimelineCollectError(f"raw archive hash mismatch: {digest}")
    return raw


def normalize_announcement(
    raw: Mapping[str, Any],
    *,
    task: TimelineTask,
    window_start: date,
    window_end: date,
    page_num: int,
    raw_hash: str,
) -> dict[str, Any]:
    """把 CNINFO 原始公告条目转成 staging 行（保留原字段 + 北京归日 + 标题提示）。"""
    title = clean_title(raw.get("announcementTitle"))
    ms = _parse_ms(raw.get("announcementTime"))
    utc_dt = announcement_utc(raw.get("announcementTime"))
    bj_date = beijing_date_from_epoch_ms(raw.get("announcementTime"))
    info = classify_title(title)
    return {
        "announcement_id": str(raw.get("announcementId") or ""),
        "stock_code": str(raw.get("secCode") or ""),
        "sec_name": str(raw.get("secName") or ""),
        "org_id": str(raw.get("orgId") or ""),
        "title": title,
        "announcement_time_ms": ms,
        "announcement_time_utc": utc_dt.isoformat() if utc_dt else None,
        "announce_date": bj_date.isoformat() if bj_date else None,
        "adjunct_url": str(raw.get("adjunctUrl") or ""),
        "adjunct_size": str(raw.get("adjunctSize") or ""),
        "adjunct_type": str(raw.get("adjunctType") or ""),
        "announcement_type": str(raw.get("announcementType") or ""),
        "page_column": str(raw.get("pageColumn") or ""),
        "category": task.category,
        "searchkey": task.searchkey,
        "query_kind": task.kind,
        "query_label": task.label,
        "query_year": task.year,
        "query_key": task.query_key,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "page_num": page_num,
        "raw_hash": raw_hash,
        "title_kind": info.kind,
        "period_type": info.period_type,
        "inferred_report_date": info.report_date.isoformat() if info.report_date else None,
        "is_summary": info.is_summary,
        "is_english": info.is_english,
    }


def parse_page(
    raw_bytes: bytes,
    *,
    raw_hash: str,
    task: TimelineTask,
    window_start: date,
    window_end: date,
    page_num: int,
) -> PageResult:
    """解析一页原始响应；结构不合法 → 抛错（由上层重试）。"""
    payload = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("CNINFO page payload is not an object")
    announcements = payload.get("announcements") or []
    if not isinstance(announcements, list):
        raise ValueError("CNINFO announcements is not a list")
    total = int(payload.get("totalRecordNum") or payload.get("totalAnnouncement") or 0)
    rows = [
        normalize_announcement(
            item,
            task=task,
            window_start=window_start,
            window_end=window_end,
            page_num=page_num,
            raw_hash=raw_hash,
        )
        for item in announcements
        if isinstance(item, dict)
    ]
    return PageResult(raw_hash=raw_hash, total=total, page_rows=len(rows), rows=rows)


# ─────────────────────────────────────────────────────────────────────────────
# HTTP 客户端（礼貌限速 + 重试 + 429 冷却）
# ─────────────────────────────────────────────────────────────────────────────


class CNInfoClient:
    """CNINFO 全市场查询客户端；全局匀速（默认 1.0s/请求），可多线程并发但共享限速。"""

    def __init__(
        self,
        *,
        interval: float = 1.0,
        timeout: float = 30.0,
        max_retries: int = 5,
        session_factory: Callable[[], requests.Session] | None = None,
    ) -> None:
        self.interval = max(0.0, float(interval))
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self._session_factory = session_factory or requests.Session
        self._lock = threading.Lock()
        self._next_allowed = 0.0
        self._local = threading.local()
        self._stats_lock = threading.Lock()
        self._requests = 0
        self._rate_limit_hits = 0
        self._retries = 0

    def stats(self) -> dict[str, int]:
        with self._stats_lock:
            return {
                "requests": self._requests,
                "rate_limit_hits": self._rate_limit_hits,
                "retries": self._retries,
            }

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._session_factory()
            session.headers.update(_DEFAULT_HEADERS)
            self._local.session = session
        return session

    def _throttle(self) -> None:
        with self._lock:
            now = time.monotonic()
            self._next_allowed = max(self._next_allowed, now)
            wait = self._next_allowed - now
            self._next_allowed += self.interval
        if wait > 0:
            time.sleep(wait)

    def _cool_down(self, seconds: float) -> None:
        with self._lock:
            self._next_allowed = max(self._next_allowed, time.monotonic() + seconds)
        time.sleep(seconds)

    def fetch(self, form: Mapping[str, str]) -> bytes:
        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            with self._stats_lock:
                self._requests += 1
            try:
                response = self._session().post(
                    CNINFO_SEARCH_URL, data=dict(form), timeout=self.timeout
                )
                if response.status_code == 429:
                    with self._stats_lock:
                        self._rate_limit_hits += 1
                    last_error = TimelineFetchError("CNINFO 429 rate limited")
                    logger.warning("CNINFO 429 (attempt %d/%d) → cooldown", attempt, self.max_retries)
                    self._cool_down(min(30.0, 5.0 * attempt))
                    continue
                if response.status_code >= 400:
                    last_error = TimelineFetchError(
                        f"CNINFO HTTP {response.status_code} page form={dict(form)}"
                    )
                else:
                    raw = response.content
                    payload = json.loads(raw.decode("utf-8"))
                    if isinstance(payload, dict) and (
                        "announcements" in payload
                        or "totalRecordNum" in payload
                        or "totalAnnouncement" in payload
                    ):
                        return raw
                    last_error = TimelineFetchError("CNINFO response missing announcement keys")
            except (requests.RequestException, ValueError, UnicodeDecodeError) as error:
                last_error = error
            if attempt < self.max_retries:
                with self._stats_lock:
                    self._retries += 1
                backoff = min(10.0, 1.5 * attempt)
                logger.warning(
                    "CNINFO fetch failed form=%s attempt=%d/%d: %r; retry in %.1fs",
                    dict(form),
                    attempt,
                    self.max_retries,
                    last_error,
                    backoff,
                )
                time.sleep(backoff)
        raise TimelineFetchError(
            f"CNINFO fetch failed after {self.max_retries} attempts: {last_error!r}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# checkpoint / 任务采集
# ─────────────────────────────────────────────────────────────────────────────


def _checkpoint_path(staging_dir: Path, task: TimelineTask) -> Path:
    return staging_dir / "cp" / f"{task.slug}.json"


def _part_path(staging_dir: Path, task: TimelineTask) -> Path:
    return staging_dir / "parts" / f"{task.slug}.jsonl"


def _part_meta_path(staging_dir: Path, task: TimelineTask) -> Path:
    return staging_dir / "parts" / f"{task.slug}.meta.json"


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _load_checkpoint(staging_dir: Path, task: TimelineTask, start: date, end: date) -> dict[str, Any]:
    path = _checkpoint_path(staging_dir, task)
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("task", {}).get("query_key") == task.query_key:
            return payload
    return {
        "version": TIMELINE_VERSION,
        "task": {
            "kind": task.kind,
            "year": task.year,
            "label": task.label,
            "category": task.category,
            "searchkey": task.searchkey,
            "query_key": task.query_key,
        },
        "window": [start.isoformat(), end.isoformat()],
        "pages": {},
        "done": False,
        "last_error": None,
        "rows": 0,
        "pages_count": 0,
    }


def _save_checkpoint(staging_dir: Path, task: TimelineTask, checkpoint: dict[str, Any]) -> None:
    _write_json_atomic(_checkpoint_path(staging_dir, task), checkpoint)


def _page_key(start: date, end: date, page: int) -> str:
    return f"{start.isoformat()}~{end.isoformat()}|p{page}"


def _ensure_page(
    staging_dir: Path,
    client: Any,
    task: TimelineTask,
    start: date,
    end: date,
    page: int,
    checkpoint: dict[str, Any],
    *,
    on_page: Callable[[str, int, int], None] | None = None,
) -> tuple[bytes, int, bool]:
    """确保一页已归档并返回 ``(raw_bytes, total, fetched_now)``。"""
    key = _page_key(start, end, page)
    entry = checkpoint["pages"].get(key)
    if entry and entry.get("hash"):
        raw = load_raw(staging_dir, entry["hash"])
        if on_page:
            on_page("cached", int(entry.get("page_rows") or 0), len(raw))
        return raw, int(entry.get("total") or 0), False
    raw = client.fetch(_form(task, start, end, page))
    digest = archive_raw(staging_dir, raw)
    payload = json.loads(raw.decode("utf-8"))
    announcements = payload.get("announcements") or []
    total = int(payload.get("totalRecordNum") or payload.get("totalAnnouncement") or 0)
    checkpoint["pages"][key] = {
        "hash": digest,
        "page": page,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "page_rows": len(announcements) if isinstance(announcements, list) else 0,
        "total": total,
        "leaf": None,
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    _save_checkpoint(staging_dir, task, checkpoint)
    if on_page:
        on_page("fetched", int(checkpoint["pages"][key]["page_rows"]), len(raw))
    return raw, total, True


def _known_total(staging_dir: Path, checkpoint: Mapping[str, Any], start: date, end: date) -> int | None:
    entry = checkpoint["pages"].get(_page_key(start, end, 1))
    if entry and entry.get("hash") and entry.get("total") is not None:
        return int(entry["total"])
    return None


def _collect_window(
    staging_dir: Path,
    client: Any,
    task: TimelineTask,
    start: date,
    end: date,
    checkpoint: dict[str, Any],
    *,
    on_page: Callable[[str, int, int], None] | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """递归采集一个日期窗：page1 探 total → 超 3000 则对半切；叶子窗逐页抓完。"""
    if stop_event is not None and stop_event.is_set():
        raise _StopRequested()
    p1_key = _page_key(start, end, 1)
    total = _known_total(staging_dir, checkpoint, start, end)
    if total is None:
        _raw, total, _ = _ensure_page(staging_dir, client, task, start, end, 1, checkpoint, on_page=on_page)
    elif p1_key not in checkpoint["pages"]:
        raise TimelineCollectError(f"checkpoint missing total for {p1_key}")
    entry = checkpoint["pages"][p1_key]
    if total > MAX_RECORDS_PER_WINDOW:
        if start >= end:
            raise TimelineCollectError(
                f"single-day window {start} has total={total} > {MAX_RECORDS_PER_WINDOW}; "
                "cannot page beyond 100; task left incomplete (needs manual board/split handling)"
            )
        entry["leaf"] = False
        _save_checkpoint(staging_dir, task, checkpoint)
        span = (end - start).days
        mid = start + timedelta(days=span // 2)
        _collect_window(staging_dir, client, task, start, mid, checkpoint, on_page=on_page, stop_event=stop_event)
        _collect_window(
            staging_dir, client, task, mid + timedelta(days=1), end, checkpoint,
            on_page=on_page, stop_event=stop_event,
        )
        return
    entry["leaf"] = True
    _save_checkpoint(staging_dir, task, checkpoint)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if pages > MAX_PAGE_NUM:
        raise TimelineCollectError(
            f"window {start}~{end} needs {pages} pages > {MAX_PAGE_NUM} without total>{MAX_RECORDS_PER_WINDOW}"
        )
    for page in range(2, pages + 1):
        if stop_event is not None and stop_event.is_set():
            raise _StopRequested()
        _ensure_page(staging_dir, client, task, start, end, page, checkpoint, on_page=on_page)
    # 叶子窗的全部数据页（含续跑时已缓存的页）都标 leaf=True；仅 page1 探针页不算数据。
    for page in range(2, pages + 1):
        checkpoint["pages"][_page_key(start, end, page)]["leaf"] = True
    _save_checkpoint(staging_dir, task, checkpoint)


def _build_part_rows(
    staging_dir: Path,
    task: TimelineTask,
    checkpoint: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], int, int]:
    """从归档的叶子页重建任务行；返回 ``(rows, leaf_pages, raw_bytes)``。"""
    rows: list[dict[str, Any]] = []
    leaf_pages = 0
    raw_size = 0
    for entry in checkpoint["pages"].values():
        if not entry.get("leaf"):
            continue
        leaf_pages += 1
        raw = load_raw(staging_dir, entry["hash"])
        raw_size += len(raw)
        start = date.fromisoformat(entry["start"])
        end = date.fromisoformat(entry["end"])
        result = parse_page(
            raw,
            raw_hash=entry["hash"],
            task=task,
            window_start=start,
            window_end=end,
            page_num=int(entry["page"]),
        )
        rows.extend(result.rows)
    return rows, leaf_pages, raw_size


def collect_task(
    staging_dir: Path,
    task: TimelineTask,
    *,
    client: Any,
    start: date,
    end: date,
    on_page: Callable[[str, int, int], None] | None = None,
    stop_event: threading.Event | None = None,
    write_part: bool = True,
) -> dict[str, Any]:
    """采集/续跑单个任务；返回任务摘要（不抛请求错误时 done=True）。"""
    staging_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = _load_checkpoint(staging_dir, task, start, end)
    part_path = _part_path(staging_dir, task)
    meta_path = _part_meta_path(staging_dir, task)
    if checkpoint.get("done") and part_path.exists() and meta_path.exists():
        return {
            "task": task.query_key,
            "done": True,
            "skipped": True,
            "rows": int(checkpoint.get("rows") or 0),
            "leaf_pages": int(checkpoint.get("pages_count") or 0),
            "error": None,
        }
    try:
        _collect_window(
            staging_dir, client, task, start, end, checkpoint, on_page=on_page, stop_event=stop_event
        )
        rows, leaf_pages, raw_size = _build_part_rows(staging_dir, task, checkpoint)
        if write_part:
            part_path.parent.mkdir(parents=True, exist_ok=True)
            temp = part_path.with_name(f"{part_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            with temp.open("w", encoding="utf-8", newline="\n") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            os.replace(temp, part_path)
            _write_json_atomic(
                meta_path,
                {
                    "task": task.query_key,
                    "kind": task.kind,
                    "year": task.year,
                    "label": task.label,
                    "category": task.category,
                    "searchkey": task.searchkey,
                    "window": [start.isoformat(), end.isoformat()],
                    "rows": len(rows),
                    "leaf_pages": leaf_pages,
                    "raw_bytes": raw_size,
                    "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                },
            )
        checkpoint.update(
            {
                "done": True,
                "last_error": None,
                "rows": len(rows),
                "pages_count": leaf_pages,
                "raw_bytes": raw_size,
                "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
        )
        _save_checkpoint(staging_dir, task, checkpoint)
        return {
            "task": task.query_key,
            "done": True,
            "skipped": False,
            "rows": len(rows),
            "leaf_pages": leaf_pages,
            "error": None,
        }
    except _StopRequested:
        checkpoint["last_error"] = "stopped (max-requests/stop)"
        _save_checkpoint(staging_dir, task, checkpoint)
        return {
            "task": task.query_key,
            "done": False,
            "skipped": False,
            "rows": 0,
            "leaf_pages": 0,
            "error": "stopped",
        }
    except Exception as error:  # noqa: BLE001 - 记录到 checkpoint 后继续其他任务
        checkpoint["last_error"] = repr(error)
        _save_checkpoint(staging_dir, task, checkpoint)
        return {
            "task": task.query_key,
            "done": False,
            "skipped": False,
            "rows": 0,
            "leaf_pages": 0,
            "error": repr(error),
        }


# ─────────────────────────────────────────────────────────────────────────────
# 运行状态 / 并发调度
# ─────────────────────────────────────────────────────────────────────────────


def load_state(staging_dir: Path) -> dict[str, Any]:
    path = staging_dir / "state.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def collect_timeline(
    tasks: Sequence[TimelineTask],
    staging_dir: Path,
    *,
    client: Any,
    date_start: date | None = None,
    date_end: date | None = None,
    workers: int = 2,
    max_requests: int | None = None,
    max_tasks: int | None = None,
    run_label: str = "",
) -> dict[str, Any]:
    """并发+全局限速执行任务列表；支持 max_requests 软停机与 checkpoint 续跑。

    ``client`` 需实现 ``fetch(form) -> bytes``；``workers`` 仅隐藏网络延迟，
    实际请求节流由 ``client`` 的全局 RateLimiter 控制。
    """
    staging_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    previous = load_state(staging_dir)
    state: dict[str, Any] = {
        "version": TIMELINE_VERSION,
        "first_started_at": previous.get("first_started_at", now),
        "updated_at": now,
        "runs": int(previous.get("runs") or 0) + 1,
        "run_label": run_label,
        "config": {
            "workers": int(workers),
            "interval": getattr(client, "interval", None),
            "date_start": date_start.isoformat() if date_start else None,
            "date_end": date_end.isoformat() if date_end else None,
            "max_requests": max_requests,
            "max_tasks": max_tasks,
        },
        "tasks_total": len(tasks),
        "tasks_done": 0,
        "tasks_failed": 0,
        "task_status": {},
        "counters": {
            "pages_fetched": 0,
            "pages_cached": 0,
            "rows_raw": 0,
            "raw_bytes": 0,
            "requests": 0,
            "rate_limit_hits": 0,
            "errors": 0,
        },
        "last_error": None,
    }
    state_lock = threading.Lock()
    state_path = staging_dir / "state.json"
    last_save = {"at": time.monotonic(), "pages": 0}
    stop_event = threading.Event()
    request_budget = {"remaining": max_requests}
    active = {"tasks_started": 0}

    def save_state() -> None:
        state["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        state["tasks_done"] = sum(1 for v in state["task_status"].values() if v.get("status") == "done")
        state["tasks_failed"] = sum(1 for v in state["task_status"].values() if v.get("status") == "failed")
        _write_json_atomic(state_path, state)
        last_save["at"] = time.monotonic()

    def on_page(kind: str, rows: int, raw_size: int) -> None:
        with state_lock:
            if kind == "fetched":
                state["counters"]["pages_fetched"] += 1
                state["counters"]["rows_raw"] += rows
                state["counters"]["raw_bytes"] += raw_size
                if request_budget["remaining"] is not None:
                    request_budget["remaining"] -= 1
                    if request_budget["remaining"] <= 0:
                        stop_event.set()
            else:
                state["counters"]["pages_cached"] += 1
            last_save["pages"] += 1
            if last_save["pages"] % 10 == 0 or time.monotonic() - last_save["at"] > 10.0:
                if hasattr(client, "stats"):
                    stats = client.stats()
                    state["counters"]["requests"] = int(stats.get("requests", 0))
                    state["counters"]["rate_limit_hits"] = int(stats.get("rate_limit_hits", 0))
                save_state()

    def run_one(task: TimelineTask) -> None:
        with state_lock:
            state["task_status"][task.slug] = {
                "query_key": task.query_key,
                "kind": task.kind,
                "year": task.year,
                "label": task.label,
                "category": task.category,
                "searchkey": task.searchkey,
                "status": "running",
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            active["tasks_started"] += 1
            if max_tasks is not None and active["tasks_started"] > max_tasks:
                stop_event.set()
        if stop_event.is_set():
            with state_lock:
                state["task_status"][task.slug]["status"] = "pending"
            return
        window = task_window(task, date_start, date_end)
        if window is None:
            with state_lock:
                state["task_status"][task.slug]["status"] = "done"
                state["task_status"][task.slug]["note"] = "empty window (outside date range)"
            return
        result = collect_task(
            staging_dir,
            task,
            client=client,
            start=window[0],
            end=window[1],
            on_page=on_page,
            stop_event=stop_event,
        )
        with state_lock:
            record = state["task_status"][task.slug]
            if result["done"]:
                record.update(
                    {
                        "status": "done",
                        "rows": result["rows"],
                        "leaf_pages": result["leaf_pages"],
                        "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    }
                )
            elif result["error"] == "stopped":
                record.update({"status": "pending", "note": "stopped by max-requests/max-tasks"})
            else:
                record.update({"status": "failed", "error": result["error"]})
                state["counters"]["errors"] += 1
                state["last_error"] = {"task": task.query_key, "error": result["error"]}
        logger.info(
            "task %s: %s rows=%s pages=%s%s",
            task.query_key,
            "done" if result["done"] else (result["error"] or "pending"),
            result.get("rows", 0),
            result.get("leaf_pages", 0),
            " (resumed/cached)" if result.get("skipped") else "",
        )

    try:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = [pool.submit(run_one, task) for task in tasks]
            for future in futures:
                future.result()
    finally:
        if hasattr(client, "stats"):
            stats = client.stats()
            state["counters"]["requests"] = int(stats.get("requests", 0))
            state["counters"]["rate_limit_hits"] = int(stats.get("rate_limit_hits", 0))
        state["stopped"] = stop_event.is_set()
        save_state()
        logger.info(
            "collect_timeline finished: tasks_done=%s/%s failed=%s pages_fetched=%s cached=%s "
            "rows_raw=%s errors=%s stopped=%s",
            state["tasks_done"],
            state["tasks_total"],
            state["tasks_failed"],
            state["counters"]["pages_fetched"],
            state["counters"]["pages_cached"],
            state["counters"]["rows_raw"],
            state["counters"]["errors"],
            state["stopped"],
        )
    return state


# ─────────────────────────────────────────────────────────────────────────────
# 去重 / 导出
# ─────────────────────────────────────────────────────────────────────────────


def _query_priority(query_kind: str, query_label: str) -> int:
    if query_kind == "periodic":
        order = {"annual": 0, "semi_annual": 1, "q1": 2, "q3": 3}
        return order.get(query_label, 9)
    return 10


def canonicalize_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """按 ``announcementId`` 去重并合并命中来源；主字段取优先级最高的一行。"""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        aid = str(row.get("announcement_id") or "").strip()
        if not aid:
            continue
        grouped[aid].append(dict(row))
    canonical: list[dict[str, Any]] = []
    for _aid, items in grouped.items():
        items.sort(key=lambda r: (_query_priority(str(r.get("query_kind")), str(r.get("query_label"))),))
        primary = items[0]
        merged: dict[str, Any] = dict(primary)
        seen_keys: list[str] = []
        categories: list[str] = []
        searchkeys: list[str] = []
        for item in items:
            key = str(item.get("query_key") or "")
            if key and key not in seen_keys:
                seen_keys.append(key)
            category = str(item.get("category") or "")
            if category and category not in categories:
                categories.append(category)
            term = str(item.get("searchkey") or "")
            if term and term not in searchkeys:
                searchkeys.append(term)
        merged["query_keys"] = seen_keys
        merged["categories"] = categories
        merged["searchkeys"] = searchkeys
        merged["hit_count"] = len(items)
        canonical.append(merged)
    canonical.sort(key=lambda r: (str(r.get("announce_date") or "9999-12-31"), r["announcement_id"]))
    return canonical


def _iter_part_files(staging_dir: Path) -> list[Path]:
    parts_dir = staging_dir / "parts"
    if not parts_dir.exists():
        return []
    return sorted(parts_dir.glob("*.jsonl"))


def export_staging(staging_dir: Path, *, write_parquet: bool = True) -> dict[str, Any]:
    """汇总已完成任务的 parts → 去重 JSONL/Parquet + 年度/标题统计。"""
    staging_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    seen_part_meta: list[dict[str, Any]] = []
    part_files = _iter_part_files(staging_dir)
    for path in part_files:
        meta_path = path.with_suffix(".meta.json")
        if meta_path.exists():
            seen_part_meta.append(json.loads(meta_path.read_text(encoding="utf-8")))
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    rows.append(json.loads(line))
    canonical = canonicalize_rows(rows)
    dedup_path = staging_dir / "announcements.jsonl"
    temp = dedup_path.with_name(f"{dedup_path.name}.{os.getpid()}.tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        for row in canonical:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(temp, dedup_path)
    if write_parquet:
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.Table.from_pylist(canonical)
        pq.write_table(table, staging_dir / "announcements.parquet", compression="zstd")

    by_query_year: dict[int, dict[str, Any]] = defaultdict(
        lambda: {"tasks_done": 0, "pages": 0, "rows_raw": 0, "by_label": defaultdict(int)}
    )
    for meta in seen_part_meta:
        year = int(meta.get("year") or 0)
        bucket = by_query_year[year]
        bucket["tasks_done"] += 1
        bucket["pages"] += int(meta.get("leaf_pages") or 0)
        bucket["rows_raw"] += int(meta.get("rows") or 0)
        bucket["by_label"][str(meta.get("label") or "")] += int(meta.get("rows") or 0)
    by_query_year_out: dict[str, Any] = {}
    for year in sorted(by_query_year):
        bucket = by_query_year[year]
        by_query_year_out[str(year)] = {
            "tasks_done": bucket["tasks_done"],
            "pages": bucket["pages"],
            "rows_raw": bucket["rows_raw"],
            "by_label": dict(bucket["by_label"]),
        }
    by_announce_year: dict[str, int] = defaultdict(int)
    by_title_kind: dict[str, int] = defaultdict(int)
    by_category: dict[str, int] = defaultdict(int)
    for row in canonical:
        by_announce_year[str(row.get("announce_date") or "")[:4] or "unknown"] += 1
        by_title_kind[str(row.get("title_kind") or "unknown")] += 1
        by_category[str(row.get("category") or "searchkey")] += 1
    period_candidates = [r for r in canonical if r.get("title_kind") == "period_report"]
    summary = {
        "version": TIMELINE_VERSION,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": "cninfo_hisAnnouncement_full_market",
        "raw_rows": len(rows),
        "unique_announcements": len(canonical),
        "period_report_candidates": len(period_candidates),
        "parts": len(part_files),
        "by_query_year": by_query_year_out,
        "by_announce_year": dict(sorted(by_announce_year.items())),
        "by_title_kind": dict(sorted(by_title_kind.items())),
        "by_category": dict(sorted(by_category.items())),
        "period_report_by_type": {
            ptype: sum(1 for r in period_candidates if r.get("period_type") == ptype)
            for ptype in ("annual", "semi_annual", "q1", "q3")
        },
        "files": {
            "announcements_jsonl": "announcements.jsonl",
            "announcements_parquet": "announcements.parquet" if write_parquet else None,
        },
    }
    _write_json_atomic(staging_dir / "summary.json", summary)
    _write_json_atomic(staging_dir / "year-stats.json", by_query_year_out)
    return summary


# ─────────────────────────────────────────────────────────────────────────────
# 与现有 announcement_registry 对照（只读）
# ─────────────────────────────────────────────────────────────────────────────


def _load_registry_rows(
    sqlite_path: Path, start: date, end: date
) -> list[dict[str, Any]]:
    import sqlite3

    uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = []
        for got in connection.execute(
            "SELECT announcement_id, stock_code, announcement_time, title "
            "FROM announcement_registry WHERE announcement_time IS NOT NULL AND announcement_time <> ''"
        ):
            bj = _beijing_date_from_iso(got["announcement_time"])
            if bj is None or bj < start or bj > end:
                continue
            rows.append(
                {
                    "announcement_id": str(got["announcement_id"]),
                    "stock_code": str(got["stock_code"]),
                    "announcement_time": str(got["announcement_time"]),
                    "title": clean_title(got["title"]),
                    "announce_date": bj.isoformat(),
                }
            )
        return rows
    finally:
        connection.close()


def _beijing_date_from_iso(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(CN_TZ).date()


def _canonical_utc(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def compare_with_registry(
    staging_dir: Path,
    sqlite_path: Path,
    start: date,
    end: date,
    *,
    report_date: date | None = None,
) -> dict[str, Any]:
    """把 staging 已采集公告与 SQLite ``announcement_registry``（只读）对照。

    - 全量对照：registry 行在日期窗内 vs staging（按 announcementId）。
    - 若给 ``report_date``，另用既有 ``select_period_report_announcements`` 在
      同一 registry 窗口内挑正期报告，检查是否都被 staging 覆盖（灰测核心）。
    """
    registry_rows = _load_registry_rows(sqlite_path, start, end)
    staging: dict[str, dict[str, Any]] = {}
    for path in _iter_part_files(staging_dir):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                bj = str(row.get("announce_date") or "")
                if bj and start.isoformat() <= bj <= end.isoformat():
                    staging[str(row.get("announcement_id"))] = row
    registry_ids = {r["announcement_id"] for r in registry_rows}
    staging_ids = set(staging)
    overlap = registry_ids & staging_ids
    missing_ids = registry_ids - staging_ids
    extra_ids = staging_ids - registry_ids
    time_mismatch: list[dict[str, Any]] = []
    title_mismatch = 0
    for rid in sorted(overlap):
        reg = next(r for r in registry_rows if r["announcement_id"] == rid)
        got = staging[rid]
        if _canonical_utc(got.get("announcement_time_utc")) != _canonical_utc(reg["announcement_time"]):
            time_mismatch.append(
                {
                    "announcement_id": rid,
                    "registry": reg["announcement_time"],
                    "staging": got.get("announcement_time_utc"),
                }
            )
        if normalize_text(got.get("title")) != normalize_text(reg["title"]):
            title_mismatch += 1
    report: dict[str, Any] = {
        "window": [start.isoformat(), end.isoformat()],
        "staging_dir": str(staging_dir),
        "registry_rows": len(registry_rows),
        "registry_unique_ids": len(registry_ids),
        "staging_unique_ids": len(staging_ids),
        "overlap_ids": len(overlap),
        "registry_missing_from_staging": len(missing_ids),
        "staging_not_in_registry": len(extra_ids),
        "time_mismatch_count": len(time_mismatch),
        "time_mismatch_examples": time_mismatch[:10],
        "title_mismatch_count": title_mismatch,
        "registry_missing_examples": [
            {"announcement_id": r["announcement_id"], "stock_code": r["stock_code"],
             "announce_date": r["announce_date"], "title": r["title"][:80]}
            for r in registry_rows if r["announcement_id"] in missing_ids
        ][:20],
        "staging_not_in_registry_examples": [
            {"announcement_id": aid, "stock_code": staging[aid].get("stock_code"),
             "announce_date": staging[aid].get("announce_date"),
             "title": str(staging[aid].get("title") or "")[:80],
             "query_keys": staging[aid].get("query_keys")}
            for aid in sorted(extra_ids)
        ][:20],
    }
    if report_date is not None:
        selection = select_period_report_announcements(registry_rows, report_date)
        chosen_ids = {c.announcement_id for c in selection.chosen.values()}
        covered = chosen_ids & staging_ids
        missing_by_id = [
            c for c in selection.chosen.values() if c.announcement_id not in staging_ids
        ]
        # 同一 (股票, 公告日, 规范化标题) 可能有两个不同 announcementId（实测 2026Q3
        # 有 5 例：registry 与 hisAnnouncement 全市场查询返回的 ID 不一致/互为重复）。
        # 此时按“语义键”判为已覆盖，并单列 alias，不把重复 ID 当缺公告。
        staging_by_semantic_key: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        for aid, row in staging.items():
            key = (
                str(row.get("stock_code") or ""),
                str(row.get("announce_date") or ""),
                normalize_text(row.get("title")),
            )
            staging_by_semantic_key[key].append(aid)
        alias_examples: list[dict[str, Any]] = []
        truly_missing: list[dict[str, Any]] = []
        for candidate in sorted(missing_by_id, key=lambda c: (c.announce_date, c.announcement_id)):
            semantic_key = (
                candidate.stock_code,
                candidate.announce_date.isoformat(),
                normalize_text(candidate.title),
            )
            alternatives = sorted(staging_by_semantic_key.get(semantic_key, []))
            if alternatives:
                alias_examples.append(
                    {
                        "chosen_announcement_id": candidate.announcement_id,
                        "stock_code": candidate.stock_code,
                        "announce_date": candidate.announce_date.isoformat(),
                        "title": candidate.title[:80],
                        "staging_alternate_ids": alternatives,
                    }
                )
            else:
                truly_missing.append(
                    {
                        "announcement_id": candidate.announcement_id,
                        "stock_code": candidate.stock_code,
                        "announce_date": candidate.announce_date.isoformat(),
                        "title": candidate.title[:80],
                    }
                )
        report["period_report"] = {
            "report_date": report_date.isoformat(),
            "registry_rows_in_window": len(registry_rows),
            "eligible_rows": selection.eligible_rows,
            "eligible_stocks": len(selection.chosen) + len(selection.ambiguous),
            "chosen_stocks": len(selection.chosen),
            "ambiguous_stocks": len(selection.ambiguous),
            "chosen_ids": len(chosen_ids),
            "chosen_covered_by_staging": len(covered),
            "chosen_missing_from_staging": len(missing_by_id),
            "chosen_missing_by_id": len(missing_by_id),
            "chosen_missing_covered_by_alternate_id": len(alias_examples),
            "chosen_truly_missing": len(truly_missing),
            "alias_examples": alias_examples[:20],
            "missing_examples": truly_missing[:20],
            "staging_period_report_ids": len(
                {
                    aid for aid, row in staging.items()
                    if row.get("title_kind") == "period_report"
                    and row.get("inferred_report_date") == report_date.isoformat()
                }
            ),
        }
    report["registry_missing_by_title_kind"] = _count_by(
        [classify_title(r["title"]).kind for r in registry_rows if r["announcement_id"] in missing_ids]
    )
    report["staging_only_by_title_kind"] = _count_by(
        [classify_title(staging[aid].get("title")).kind for aid in extra_ids]
    )
    return report


def _count_by(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for value in values:
        counts[value] += 1
    return dict(sorted(counts.items()))


__all__ = [
    "CNInfoClient",
    "CNINFO_SEARCH_URL",
    "MAX_PAGE_NUM",
    "MAX_RECORDS_PER_WINDOW",
    "PAGE_SIZE",
    "PERIOD_CATEGORIES",
    "PROFILE_SEARCHKEY_GROUPS",
    "SEARCHKEY_GROUPS",
    "TimelineCollectError",
    "TimelineFetchError",
    "TimelineTask",
    "TitleInfo",
    "build_tasks",
    "canonicalize_rows",
    "classify_title",
    "clean_title",
    "collect_task",
    "collect_timeline",
    "compare_with_registry",
    "export_staging",
    "infer_period_from_title",
    "load_state",
    "task_window",
]
