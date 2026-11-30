"""lineage 七项计数的**流式**实现：迷你库把七格语义一格格钉死（reports/197 §5）。

背景：原实现是一条大查询 —— 把 `source_audit`（正式库 2,500 万行）的 `audit_hash`
CTE 物化后连做 5 次子查询/相关子查询，单语句进程峰值 7.1 GB。现在拆成 3 条流式
聚合（`app/core/data_quality.py` 的 `_LINEAGE_HASH_FORM_SQL` /
`_LINEAGE_ORPHAN_BATCH_SQL` / `_LINEAGE_ARCHIVE_SQL`，由 `_lineage_counts()` 拼接）。
本测试不连正式库：`tmp_path` 里造迷你 DuckDB，逐行注明**为什么**落进哪一格。

fixture（`_build_mini_db`）：

raw_response_archive_valid_hash（2 行）= {VALID_A, VALID_B}
raw_response_archive（2 行，active 热表）：
    1. (PAYLOAD_NEW, b'{"ok": 1}')  ← 正数 payload 但**不在** valid_hash 表 → 只能靠
       `valid_hashes` 的回退分支（UNION ALL 后半段）算"有归档"
    2. (EMPTY_PAYLOAD, b'')        ← payload 为空 → 既不算有效归档，又计入空 payload
fetch_batch（5 行，见下表）／source_audit（9 行，见下表）

source_audit 每行落格：
| id | fetch_batch_id | raw_response_hash | 计进哪一格 |
|----|----------------|-------------------|-----------|
|  1 | 'b-normal'     | VALID_A           | 七格全 0：64 位有效摘要 + 批次存在 + 无空 payload |
|  2 | 'b-normal'     | 'a'*60            | invalid_hash_rows=1（60 位且非 legacy 形态） |
|  3 | 'b-normal'     | LEGACY_MD5        | legacy_hash_rows=1（32 位十六进制；LENGTH≠64 但**不**计 invalid） |
|  4 | NULL           | VALID_B           | orphan_batch_rows=1（fetch_batch_id IS NULL） |
|  5 | 'b-missing'    | VALID_A           | orphan_batch_rows=1（fetch_batch 里没有这个 batch_id） |
|  6 | 'b-normal'     | EMPTY_PAYLOAD     | audit_archive_gap_rows=1（不在 valid_hashes）+ empty_archive_payload_rows=1 |
|  7 | 'b-normal'     | PAYLOAD_NEW       | 七格全 0：valid_hashes 回退分支覆盖它（正数 payload 热表行） |
|  8 | 'b-normal'     | NEVER_ARCHIVED    | audit_archive_gap_rows=1（既不在 valid_hash 表也无热表行） |
|  9 | NULL           | NULL              | orphan_batch_rows=1；hash 为 NULL 不计 invalid/legacy/缺口/空 payload |

fetch_batch 每行落格：
| batch_id | raw_response_hash | 计进哪一格 |
|----------|-------------------|-----------|
| 'b-normal'        | VALID_A          | 0：64 位且在 valid_hashes 里 → 有归档 |
| 'b-legacy-md5'    | LEGACY_MD5       | legacy_archive_gap_batches=1（32 位十六进制 + 无归档） |
| 'b-legacy-endpoint'| LEGACY_ENDPOINT | legacy_archive_gap_batches=1（`<endpoint>:<16 位十六进制>` + 无归档） |
| 'b-gap'           | NEVER_ARCHIVED   | batch_archive_gap_rows=1（64 位非 legacy + 无归档 = 真缺口） |
| 'b-endpoint-8hex' | ENDPOINT_SHORT   | batch_archive_gap_rows=1：只有 8 位十六进制，原表达式要求 `[0-9a-f]{16,32}` → 真缺口而非 legacy |
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import duckdb

from app.core.data_quality import _lineage_counts

LEGACY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"  # 32 位十六进制（MD5 时代摘要形态）
LEGACY_ENDPOINT = "xjllbAjaxNew:0123456789abcdef"  # `<endpoint>:<16 位十六进制>` 形态
ENDPOINT_SHORT = "xjllbAjaxNew:abcd1234"  # 只有 8 位十六进制 → 不是 legacy

EXPECTED_LINEAGE = {
    "invalid_hash_rows": 1,  # 60 位那条
    "legacy_hash_rows": 1,  # 32 位十六进制那条
    "orphan_batch_rows": 3,  # batch_id IS NULL ×2 + batch_id 不存在 ×1
    "audit_archive_gap_rows": 2,  # 空 payload 的 hash + 从未归档的 hash
    "empty_archive_payload_rows": 1,  # 指向 b'' payload 的那条
    "batch_archive_gap_rows": 2,  # 64 位缺归档 ×1 + 8 位十六进制 endpoint 形态 ×1
    "legacy_archive_gap_batches": 2,  # 32 位 MD5 ×1 + `<endpoint>:<16 位 hex>` ×1
}


def _h(tag: str) -> str:
    """稳定的 64 位十六进制摘要（现内容寻址形态）。"""
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


class _TempDuck:
    """最小 DuckDBStore 替身：只要 db_path + read_query（与真实签名一致）。"""

    def __init__(self, path: Path) -> None:
        self.db_path = path
        self._conn = duckdb.connect(str(path))
        self.calls: list[str] = []

    def read_query(self, sql: str, params: list | None = None) -> list[dict]:
        self.calls.append(" ".join(sql.split()))
        cursor = self._conn.execute(sql, params or [])
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def close(self) -> None:
        self._conn.close()


def _build_mini_db(path: Path) -> _TempDuck:
    duck = _TempDuck(path)
    valid_a, valid_b = _h("valid-a"), _h("valid-b")
    payload_new, empty_payload = _h("payload-new"), _h("empty-payload")
    never_archived = _h("never-archived")

    duck._conn.execute("CREATE TABLE raw_response_archive_valid_hash (raw_response_hash VARCHAR)")
    duck._conn.executemany(
        "INSERT INTO raw_response_archive_valid_hash VALUES (?)",
        [[valid_a], [valid_b]],
    )
    duck._conn.execute(
        "CREATE TABLE raw_response_archive (raw_response_hash VARCHAR, payload BLOB)"
    )
    duck._conn.executemany(
        "INSERT INTO raw_response_archive VALUES (?, ?)",
        [[payload_new, b'{"ok": 1}'], [empty_payload, b""]],
    )
    duck._conn.execute("CREATE TABLE fetch_batch (batch_id VARCHAR, raw_response_hash VARCHAR)")
    duck._conn.executemany(
        "INSERT INTO fetch_batch VALUES (?, ?)",
        [
            ["b-normal", valid_a],  # 64 位 + 有归档 → 0
            ["b-legacy-md5", LEGACY_MD5],  # legacy 形态 1 + 无归档
            ["b-legacy-endpoint", LEGACY_ENDPOINT],  # legacy 形态 2 + 无归档
            ["b-gap", never_archived],  # 64 位非 legacy + 无归档 = 真缺口
            ["b-endpoint-8hex", ENDPOINT_SHORT],  # 8 位十六进制 → 不匹配 legacy 正则
        ],
    )
    duck._conn.execute(
        "CREATE TABLE source_audit (id INTEGER, fetch_batch_id VARCHAR, raw_response_hash VARCHAR)"
    )
    duck._conn.executemany(
        "INSERT INTO source_audit VALUES (?, ?, ?)",
        [
            [1, "b-normal", valid_a],  # 正常行 → 0
            [2, "b-normal", "a" * 60],  # 60 位非 legacy → invalid
            [3, "b-normal", LEGACY_MD5],  # 32 位十六进制 → legacy
            [4, None, valid_b],  # batch_id IS NULL → orphan
            [5, "b-missing", valid_a],  # 批次不存在 → orphan
            [6, "b-normal", empty_payload],  # 归档缺口 + 空 payload 双计
            [7, "b-normal", payload_new],  # 走 valid_hashes 回退分支 → 0
            [8, "b-normal", never_archived],  # 归档缺口
            [9, None, None],  # 脏行：NULL hash 只影响 orphan
        ],
    )
    return duck


def test_lineage_counts_match_hand_computed_grid(tmp_path: Path) -> None:
    """七格逐字等于手算值；实现必须是**多条**流式聚合而不是一条大查询。"""
    duck = _build_mini_db(tmp_path / "lineage.duckdb")
    try:
        counts = _lineage_counts(duck)
    finally:
        duck.close()
    assert counts == EXPECTED_LINEAGE
    # 拆成若干条流式聚合（原实现是 1 条带 5 个标量子查询的大查询 → 回退会被这条挡住）。
    assert 2 <= len(duck.calls) <= 4, duck.calls
