"""CNINFO 全市场历史公告时间底账采集器：纯函数 + 切窗/续跑 + 去重导出 + registry 对照。

本文件只使用 `tmp_path` 与 FakeClient，不访问网络、不触碰正式库/正式 sqlite。
钉死的口径（详见 `app/core/announcement_timeline.py` 模块文档）：

1. CNINFO ``pageSize=30``、``pageNum<=100``；超过 3000 条必须按日期窗对半切；
   单日仍 >3000 显式失败，不静默截断。
2. 全市场四类定期报告 + 更正/修订 searchkey；不抓 ``stock`` 参数。
3. ``announcementTime`` 为 UTC 毫秒；**北京自然日**归日（16:00 UTC → 次日）。
4. 原始响应按未压缩字节 sha256 归档（gzip）；每页 checkpoint；任务完成才写 part，
   重跑自动复用缓存页、不重复请求。
5. 去重按 ``announcementId``，保留命中 query_keys/categories/searchkeys，主行优先定期报告。
6. 与 SQLite ``announcement_registry`` 只读对照，含既有正期报告挑选规则回放。
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.announcement_timeline import (
    MAX_PAGE_NUM,
    MAX_RECORDS_PER_WINDOW,
    PAGE_SIZE,
    TimelineFetchError,
    TimelineTask,
    beijing_date_from_epoch_ms,
    build_tasks,
    canonicalize_rows,
    classify_title,
    clean_title,
    collect_timeline,
    compare_with_registry,
    export_staging,
    infer_period_from_title,
    load_raw,
    parse_page,
    task_window,
)

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import collect_cninfo_announcement_timeline as script  # noqa: E402

TITLES = {
    "category_ndbg_szsh": "测试公司2025年年度报告",
    "category_bndbg_szsh": "测试公司2025年半年度报告",
    "category_yjdbg_szsh": "测试公司2026年第一季度报告",
    "category_sjdbg_szsh": "测试公司2026年第三季度报告",
}


def _utc_ms(day: date, hour: int = 16) -> int:
    return int(datetime.combine(day, time(hour, 0), tzinfo=UTC).timestamp() * 1000)


def test_timezone_rollover_and_utc_preserved() -> None:
    # CNINFO 16:00 UTC = 北京次日 00:00；不能把 UTC 日期当公告日。
    ms = _utc_ms(date(2026, 10, 29))
    assert beijing_date_from_epoch_ms(ms) == date(2026, 10, 30)
    assert beijing_date_from_epoch_ms(str(ms)) == date(2026, 10, 30)
    assert beijing_date_from_epoch_ms("") is None
    assert beijing_date_from_epoch_ms("not-a-number") is None


def test_title_classification_reuses_frd_rules() -> None:
    assert infer_period_from_title("康美药业2018年年度报告") == ("annual", date(2018, 12, 31))
    assert infer_period_from_title("康美药业2024年半年度报告") == (
        "semi_annual",
        date(2024, 6, 30),
    )
    assert infer_period_from_title("某公司2026年第一季度报告") == ("q1", date(2026, 3, 31))
    assert infer_period_from_title("某公司2024年第三季度报告") == ("q3", date(2024, 9, 30))
    assert infer_period_from_title("关于前期会计差错更正的公告") == (None, None)

    assert classify_title("康美药业2018年年度报告").kind == "period_report"
    assert classify_title("康美药业2024年半年度报告").kind == "period_report"
    assert classify_title("康美药业2018年年度报告摘要").kind == "summary"
    assert classify_title("康美药业2018年年度报告（修订版）").kind == "period_excluded"
    assert classify_title("康美药业2018年年度报告（更正后）").kind == "period_excluded"
    assert classify_title("康美药业2018年年度报告（英文版）").kind == "english"
    assert classify_title("关于前期会计差错更正的公告").kind == "correction_related"
    # 年报不能吃掉半年报。
    semi = classify_title("某公司2024年半年度报告")
    assert (semi.period_type, semi.report_date) == ("semi_annual", date(2024, 6, 30))
    # 高亮标签清洗。
    assert clean_title("关于<em>会计差错</em>更正的公告") == "关于会计差错更正的公告"
    assert classify_title("<em>2024年年度报告</em>").kind == "period_report"


def test_build_tasks_profiles_and_window() -> None:
    core = build_tasks([2006, 2026], profile="core")
    assert len(core) == 2 * (4 + 7)
    # 默认先做近年。
    assert {task.year for task in core[:11]} == {2026}
    assert [task.label for task in core[:4]] == ["annual", "semi_annual", "q1", "q3"]
    terms = [task.searchkey for task in core if task.kind == "searchkey"]
    assert "会计差错" in terms and "更正" in terms and "修订版" in terms
    assert "修订" not in terms and "补充" not in terms
    # 每个 searchkey 的 query_key/slug 必须唯一，否则 checkpoint/part 会互相覆盖。
    assert len({task.query_key for task in core}) == len(core)
    assert "searchkey:更正:2026" in {task.query_key for task in core}

    full = build_tasks([2026], profile="full")
    full_terms = [task.searchkey for task in full if task.kind == "searchkey"]
    assert "修订" in full_terms and "补充" in full_terms
    assert len(full) == 4 + 9

    periodic = build_tasks([2026], profile="periodic")
    assert len(periodic) == 4 and all(task.kind == "periodic" for task in periodic)

    only = build_tasks([2026], profile="core", categories=["annual"], searchkeys=[])
    assert len(only) == 1 and only[0].category == "category_ndbg_szsh"

    task = TimelineTask("periodic", 2026, "annual", category="category_ndbg_szsh")
    assert task_window(task, date(2026, 10, 1), date(2026, 10, 31)) == (
        date(2026, 10, 1),
        date(2026, 10, 31),
    )
    assert task_window(task, date(2027, 1, 1), None) is None


def test_parse_page_normalizes_and_keeps_raw_fields() -> None:
    task = TimelineTask("periodic", 2026, "q3", category="category_sjdbg_szsh")
    raw_items = [
        {
            "secCode": "002714",
            "secName": "牧原股份",
            "orgId": "9900024444",
            "announcementId": "1225706704",
            "announcementTitle": "牧原股份2026年<em>第三季度报告</em>（更正后）",
            "announcementTime": str(_utc_ms(date(2026, 12, 3))),
            "adjunctUrl": "finalpage/2026-12-04/1225706704.PDF",
            "adjunctSize": "1024",
            "adjunctType": "PDF",
            "announcementType": "01010503",
            "pageColumn": "SZSE",
        }
    ]
    raw = json.dumps({"totalRecordNum": 31, "announcements": raw_items}).encode()
    from app.core.announcement_timeline import sha256_hex

    digest = sha256_hex(raw)
    page = parse_page(
        raw,
        raw_hash=digest,
        task=task,
        window_start=date(2026, 12, 1),
        window_end=date(2026, 12, 31),
        page_num=1,
    )
    assert (page.total, page.page_rows, len(page.rows)) == (31, 1, 1)
    row = page.rows[0]
    assert row["announcement_id"] == "1225706704"
    assert row["stock_code"] == "002714"
    assert row["org_id"] == "9900024444"
    assert row["title"] == "牧原股份2026年第三季度报告（更正后）"
    assert row["announcement_time_utc"] == "2026-12-03T16:00:00+00:00"
    assert row["announce_date"] == "2026-12-04"  # UTC 16:00 → 北京次日
    assert row["adjunct_url"] == "finalpage/2026-12-04/1225706704.PDF"
    assert row["category"] == "category_sjdbg_szsh"
    assert row["query_kind"] == "periodic"
    assert row["title_kind"] == "period_excluded"
    assert row["inferred_report_date"] == "2026-09-30"
    assert row["raw_hash"] == digest

    with pytest.raises((ValueError, json.JSONDecodeError)):
        parse_page(b"not json", raw_hash=digest, task=task,
                   window_start=date(2026, 12, 1), window_end=date(2026, 12, 31), page_num=1)


class FakeClient:
    """按日期窗生成假 CNINFO 响应；验证切窗/分页/续跑且不发真网络。"""

    def __init__(
        self,
        *,
        periodic_per_day: int = 10,
        search_total: int = 45,
        fail_after: int | None = None,
        constant_total: int | None = None,
    ) -> None:
        self.periodic_per_day = periodic_per_day
        self.search_total = search_total
        self.fail_after = fail_after
        self.constant_total = constant_total
        self.requests = 0
        self.forms: list[dict[str, str]] = []

    def _total(self, form: dict[str, str], start: date, end: date) -> int:
        if self.constant_total is not None:
            return self.constant_total
        category = form.get("category") or ""
        if category:
            return ((end - start).days + 1) * self.periodic_per_day
        return self.search_total

    def fetch(self, form: dict[str, str]) -> bytes:
        if self.fail_after is not None and self.requests >= self.fail_after:
            raise TimelineFetchError("injected failure")
        self.requests += 1
        self.forms.append(dict(form))
        start_s, end_s = form["seDate"].split("~")
        start, end = date.fromisoformat(start_s), date.fromisoformat(end_s)
        page = int(form["pageNum"])
        assert page <= MAX_PAGE_NUM
        assert form["pageSize"] == str(PAGE_SIZE)
        assert form["stock"] == ""
        total = self._total(form, start, end)
        n = max(0, min(PAGE_SIZE, total - (page - 1) * PAGE_SIZE))
        key = form.get("category") or form.get("searchkey") or "general"
        title = TITLES.get(key, "关于前期会计差错更正的公告")
        items = []
        for i in range(n):
            index = (page - 1) * PAGE_SIZE + i + 1
            aid = f"{key}-{start_s}-{index:05d}"
            announce_day = start + timedelta(days=(index - 1) // 40)
            items.append(
                {
                    "secCode": f"{index:06d}",
                    "secName": "测试公司",
                    "orgId": "org-test",
                    "announcementId": aid,
                    "announcementTitle": title,
                    "announcementTime": str(_utc_ms(announce_day)),
                    "adjunctUrl": f"finalpage/test/{aid}.PDF",
                    "adjunctSize": "10",
                    "adjunctType": "PDF",
                    "announcementType": "0101",
                    "pageColumn": "SZSE",
                }
            )
        payload = {"totalRecordNum": total, "totalpages": (total + PAGE_SIZE - 1) // PAGE_SIZE,
                   "announcements": items}
        return json.dumps(payload, ensure_ascii=False).encode()


def _one_task(year: int = 2006, category: str = "category_ndbg_szsh") -> list[TimelineTask]:
    return [TimelineTask("periodic", year, "annual", category=category)]


def test_adaptive_window_split_pages_and_raw_archive(tmp_path: Path) -> None:
    staging = tmp_path / "stg"
    client = FakeClient(periodic_per_day=10)  # 2006 全年 3650 条 > 3000 → 必须切窗
    state = collect_timeline(_one_task(), staging, client=client, workers=1)
    assert state["tasks_done"] == 1 and state["tasks_failed"] == 0
    # 初始探针 page1(1) + 两半叶窗各 61 页 = 123 次（半窗按日期中点对半切）。
    assert client.requests == 123
    assert state["counters"]["pages_fetched"] == 123
    assert all(int(form["pageNum"]) <= MAX_PAGE_NUM for form in client.forms)
    assert all(form["pageSize"] == "30" for form in client.forms)
    assert all(form["stock"] == "" and form["column"] == "sse" for form in client.forms)

    # 除了全年探针窗，所有叶子窗总量都 <= 3000。
    probe = [f for f in client.forms if f["pageNum"] == "1" and "2006-01-01~2006-12-31" in f["seDate"]]
    assert len(probe) == 1
    leaf_forms = [f for f in client.forms if "2006-01-01~2006-12-31" not in f["seDate"]]
    assert leaf_forms
    for form in leaf_forms:
        s, e = form["seDate"].split("~")
        days = (date.fromisoformat(e) - date.fromisoformat(s)).days + 1
        assert days * 10 <= MAX_RECORDS_PER_WINDOW

    # 叶子行数 = 3650；parts 行数 3650；原始归档 hash 可回读校验。
    part = staging / "parts" / "periodic_annual_2006.jsonl"
    rows = [json.loads(line) for line in part.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 3650
    assert {r["title_kind"] for r in rows} == {"period_report"}
    assert {r["announce_date"][:4] for r in rows} == {"2006"}
    # 所有假公告为 UTC 16:00 → 北京归日比 UTC 日期晚一天（2006-01-01 16:00Z → 01-02）。
    assert min(r["announce_date"] for r in rows) == "2006-01-02"
    assert all(r["announcement_time_utc"].endswith("T16:00:00+00:00") for r in rows)
    raw_files = list((staging / "raw").glob("*.json.gz"))
    assert len(raw_files) == 123
    for path in raw_files[:5]:
        raw = load_raw(staging, path.name.removesuffix(".json.gz"))
        assert raw.startswith(b"{")
        assert gzip.decompress(path.read_bytes()) == raw

    summary = export_staging(staging)
    assert summary["raw_rows"] == 3650
    assert summary["unique_announcements"] == 3650
    assert summary["period_report_candidates"] == 3650
    assert summary["by_query_year"]["2006"]["tasks_done"] == 1
    assert (staging / "announcements.parquet").exists()
    # 再次采集：全部 done，零请求。
    again = FakeClient(periodic_per_day=10)
    state2 = collect_timeline(_one_task(), staging, client=again, workers=1)
    assert again.requests == 0
    assert state2["tasks_done"] == 1
    assert state2["counters"]["pages_cached"] == 0  # 已完成任务整任务跳过，不动缓存页


def test_partial_failure_then_resume_reuses_checkpoint(tmp_path: Path) -> None:
    staging = tmp_path / "stg"
    first = FakeClient(periodic_per_day=10, fail_after=5)
    state = collect_timeline(_one_task(), staging, client=first, workers=1)
    assert first.requests == 5
    assert state["tasks_done"] == 0 and state["tasks_failed"] == 1
    assert not (staging / "parts" / "periodic_annual_2006.jsonl").exists()
    cp = json.loads((staging / "cp" / "periodic_annual_2006.json").read_text(encoding="utf-8"))
    assert cp["done"] is False and len(cp["pages"]) == 5
    assert "injected failure" in cp["last_error"]

    second = FakeClient(periodic_per_day=10)
    state2 = collect_timeline(_one_task(), staging, client=second, workers=1)
    assert state2["tasks_done"] == 1 and state2["tasks_failed"] == 0
    # 5 页复用缓存：123 - 5 = 118 次新请求。
    assert second.requests == 118
    # 3 个数据页（leaf p2-p4）复用缓存；探针/叶子 page1 通过 total 缓存复用但不计页。
    assert state2["counters"]["pages_cached"] == 3
    rows = (staging / "parts" / "periodic_annual_2006.jsonl").read_text(encoding="utf-8").splitlines()
    assert len([line for line in rows if line.strip()]) == 3650


def test_max_requests_stops_and_resumes(tmp_path: Path) -> None:
    staging = tmp_path / "stg"
    first = FakeClient(periodic_per_day=10)
    state = collect_timeline(_one_task(), staging, client=first, workers=1, max_requests=3)
    assert first.requests == 3
    assert state["stopped"] is True and state["tasks_done"] == 0
    second = FakeClient(periodic_per_day=10)
    state2 = collect_timeline(_one_task(), staging, client=second, workers=1)
    assert state2["tasks_done"] == 1 and state2["tasks_failed"] == 0
    assert second.requests == 120
    assert first.requests + second.requests == 123


def test_single_day_over_cap_fails_explicitly(tmp_path: Path) -> None:
    staging = tmp_path / "stg"
    client = FakeClient(constant_total=5000)
    state = collect_timeline(
        _one_task(), staging, client=client, workers=1,
        date_start=date(2006, 1, 1), date_end=date(2006, 1, 1),
    )
    assert client.requests == 1  # 只探一次 page1，不抓 page>100
    assert state["tasks_failed"] == 1 and state["tasks_done"] == 0
    cp = json.loads((staging / "cp" / "periodic_annual_2006.json").read_text(encoding="utf-8"))
    assert "single-day window" in cp["last_error"]
    assert not (staging / "parts" / "periodic_annual_2006.jsonl").exists()


def test_canonicalize_dedupes_and_keeps_all_hit_sources() -> None:
    base = {
        "announcement_id": "1224763969",
        "stock_code": "603398",
        "title": "测试公司2025年第三季度报告",
        "announcement_time_utc": "2025-10-30T16:00:00+00:00",
        "announce_date": "2025-10-31",
        "title_kind": "period_report",
        "period_type": "q3",
        "inferred_report_date": "2025-09-30",
    }
    search = dict(base, query_kind="searchkey", query_label="searchkey", query_key="searchkey:修订:2025",
                  category="", searchkey="修订")
    periodic = dict(base, query_kind="periodic", query_label="q3", query_key="periodic:q3:2025",
                    category="category_sjdbg_szsh", searchkey="")
    other = dict(base, announcement_id="", title="空 id")
    rows = canonicalize_rows([search, periodic, other])
    assert len(rows) == 1
    row = rows[0]
    assert row["query_kind"] == "periodic"  # 主行优先定期报告类别
    assert row["hit_count"] == 2
    assert set(row["query_keys"]) == {"periodic:q3:2025", "searchkey:修订:2025"}
    assert row["categories"] == ["category_sjdbg_szsh"]
    assert row["searchkeys"] == ["修订"]


def test_export_staging_dedupes_and_writes_parquet(tmp_path: Path) -> None:
    staging = tmp_path / "stg"
    parts = staging / "parts"
    parts.mkdir(parents=True)
    row_a = {
        "announcement_id": "A1", "stock_code": "600000", "title": "测试公司2026年第三季度报告",
        "announcement_time_utc": "2026-10-29T16:00:00+00:00", "announce_date": "2026-10-30",
        "title_kind": "period_report", "period_type": "q3", "inferred_report_date": "2026-09-30",
        "query_kind": "periodic", "query_label": "q3", "query_key": "periodic:q3:2026",
        "category": "category_sjdbg_szsh", "searchkey": "",
    }
    row_b = dict(row_a, query_kind="searchkey", query_label="searchkey", query_key="searchkey:更正:2026",
                 category="", searchkey="更正")
    with (parts / "periodic_q3_2026.jsonl").open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(row_a, ensure_ascii=False) + "\n")
    with (parts / "searchkey_更正_2026.jsonl").open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(row_b, ensure_ascii=False) + "\n")
    (parts / "periodic_q3_2026.meta.json").write_text(
        json.dumps({"task": "periodic:q3:2026", "kind": "periodic", "year": 2026, "label": "q3",
                    "category": "category_sjdbg_szsh", "searchkey": "", "rows": 1,
                    "leaf_pages": 1, "raw_bytes": 10}), encoding="utf-8")
    (parts / "searchkey_更正_2026.meta.json").write_text(
        json.dumps({"task": "searchkey:更正:2026", "kind": "searchkey", "year": 2026, "label": "searchkey",
                    "category": "", "searchkey": "更正", "rows": 1, "leaf_pages": 1,
                    "raw_bytes": 10}), encoding="utf-8")
    summary = export_staging(staging)
    assert summary["raw_rows"] == 2
    assert summary["unique_announcements"] == 1
    assert summary["period_report_candidates"] == 1
    assert summary["by_query_year"]["2026"]["tasks_done"] == 2
    assert summary["by_query_year"]["2026"]["rows_raw"] == 2
    assert summary["by_title_kind"]["period_report"] == 1
    assert summary["by_category"]["category_sjdbg_szsh"] == 1
    lines = (staging / "announcements.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["hit_count"] == 2
    import pyarrow.parquet as pq

    table = pq.read_table(staging / "announcements.parquet")
    assert table.num_rows == 1


def _write_staging_part(staging: Path, rows: list[dict[str, Any]]) -> None:
    part = staging / "parts" / "manual.jsonl"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def test_compare_with_registry_readonly_and_report_date(tmp_path: Path) -> None:
    sqlite_path = tmp_path / "registry.sqlite"
    con = sqlite3.connect(sqlite_path)
    con.execute(
        "CREATE TABLE announcement_registry "
        "(announcement_id TEXT, stock_code TEXT, announcement_time TEXT, title TEXT, fetched_at TEXT)"
    )
    con.executemany(
        "INSERT INTO announcement_registry VALUES (?, ?, ?, ?, ?)",
        [
            ("1001", "600000", "2026-10-29 16:00:00+00:00", "测试公司2026年第三季度报告", "t"),
            ("1002", "600000", "2026-10-29 16:00:00+00:00", "关于前期会计差错更正的公告", "t"),
            ("1003", "000001", "2026-10-20 16:00:00+00:00", "测试公司2026年第三季度报告", "t"),
            ("1004", "000002", "2026-10-25 16:00:00+00:00", "关于2026年半年度报告的更正公告", "t"),
            ("1005", "600000", "2026-11-02 16:00:00+00:00", "测试公司2026年第三季度报告", "t"),
        ],
    )
    con.commit()
    con.close()

    def row(aid: str, code: str, title: str, kind: str, ptype: str | None, rdate: str | None,
            utc: str, bj: str) -> dict[str, Any]:
        return {
            "announcement_id": aid, "stock_code": code, "title": title,
            "announcement_time_utc": utc, "announce_date": bj, "title_kind": kind,
            "period_type": ptype, "inferred_report_date": rdate,
            "query_kind": "periodic", "query_label": "q3", "query_key": "periodic:q3:2026",
            "category": "category_sjdbg_szsh", "searchkey": "",
        }

    staging = tmp_path / "stg"
    _write_staging_part(
        staging,
        [
            row("1001", "600000", "测试公司2026年第三季度报告", "period_report", "q3",
                "2026-09-30", "2026-10-29T16:00:00+00:00", "2026-10-30"),
            row("1002", "600000", "关于前期会计差错更正的公告", "correction_related", None, None,
                "2026-10-29T15:00:00+00:00", "2026-10-29"),
            row("2000", "600000", "测试公司2026年第三季度报告", "period_report", "q3",
                "2026-09-30", "2026-10-29T16:00:00+00:00", "2026-10-30"),
        ],
    )
    report = compare_with_registry(
        staging, sqlite_path, date(2026, 10, 1), date(2026, 10, 31), report_date=date(2026, 9, 30)
    )
    assert report["registry_rows"] == 4  # 1005 在 11 月被日期窗剔除
    assert report["staging_unique_ids"] == 3
    assert report["overlap_ids"] == 2
    assert report["registry_missing_from_staging"] == 2
    assert report["staging_not_in_registry"] == 1
    assert report["time_mismatch_count"] == 1
    assert report["title_mismatch_count"] == 0
    period = report["period_report"]
    assert period["chosen_stocks"] == 2  # 1001 与 1003（1004 是更正公告，非正期）
    assert period["chosen_covered_by_staging"] == 1
    assert period["chosen_missing_from_staging"] == 1
    assert period["chosen_missing_by_id"] == 1
    assert period["chosen_missing_covered_by_alternate_id"] == 0
    assert period["chosen_truly_missing"] == 1
    assert period["staging_period_report_ids"] == 2
    assert report["registry_missing_by_title_kind"] == {
        "period_excluded": 1,
        "period_report": 1,
    }
    assert report["staging_only_by_title_kind"] == {"period_report": 1}
    # 只读：原 sqlite 字节不变，行数仍 5。
    assert sqlite_path.stat().st_size > 0
    check = sqlite3.connect(sqlite_path)
    assert check.execute("select count(*) from announcement_registry").fetchone()[0] == 5
    check.close()


def test_script_plan_and_parse_years(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert script.parse_years("2006-2008,2026") == [2006, 2007, 2008, 2026]
    assert script.parse_years("2026") == [2026]
    with pytest.raises(ValueError):
        script.parse_years("2008-2006")
    staging = tmp_path / "not_created_by_plan"
    with caplog.at_level("INFO"):
        rc = script.main(
            ["--plan", "--years", "2026", "--profile", "periodic", "--staging-dir", str(staging)]
        )
    assert rc == 0
    assert not staging.exists()
    assert "periodic=4 searchkey=0" in caplog.text


def test_dynamic_bj_date_and_ms_roundtrip() -> None:
    # 北京 2026-10-30 00:00 == UTC 2026-10-29 16:00。
    ms = _utc_ms(date(2026, 10, 29))
    assert beijing_date_from_epoch_ms(ms) == date(2026, 10, 30)
    assert _utc_ms(date(2026, 10, 30), hour=15) == ms + 23 * 3600 * 1000
