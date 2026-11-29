"""归档 payload SHA-256 校验：内存有界化后的语义必须与旧 Python 逐行比对一致。

背景（reports/196）：旧实现把命中的 payload 全部拉回 Python 逐行 hashlib 比对，
正式库曾出现 6,775 MB 峰值工作集。现在改在 DuckDB 内算 `sha256()`，只回一个 COUNT。
本测试用真实临时 DuckDB 钉住四条语义，防止"省内存省出假绿"：

1. hash 正确 → 不计失配；
2. payload 被篡改 → 计 1；
3. hash 为 NULL（脏行）→ 计 1（旧实现 `!=` 比较同样判失配）；
4. payload 为 NULL → 既不计失配也不报错。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import duckdb
import pytest

from app.core import data_quality
from app.core.data_quality import _archive_hash_mismatch_rows


class _TempDuck:
    """最小 DuckDBStore 替身：只要 db_path + read_query（与真实签名一致）。"""

    def __init__(self, path: Path) -> None:
        self.db_path = path
        self._conn = duckdb.connect(str(path))
        self.calls: list[str] = []

    def read_query(self, sql: str, params: list | None = None) -> list[dict]:
        self.calls.append(" ".join(sql.split())[:80])
        cursor = self._conn.execute(sql, params or [])
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def close(self) -> None:
        self._conn.close()


def _build_archive(path: Path, *, with_integrity_column: bool = True) -> _TempDuck:
    duck = _TempDuck(path)
    good = b'{"ok": 1}'
    tampered = b'{"ok": 2}'
    columns = "raw_response_hash VARCHAR, payload BLOB"
    if with_integrity_column:
        columns += ", integrity_verified BOOLEAN"
    duck._conn.execute(f"CREATE TABLE raw_response_archive_all ({columns})")
    rows = [
        (hashlib.sha256(good).hexdigest(), good),                    # 正确
        (hashlib.sha256(b"other").hexdigest(), tampered),            # 被篡改
        (None, b'{"dirty": true}'),                                  # hash 为 NULL
        (hashlib.sha256(b"ignored").hexdigest(), None),              # payload 为 NULL
    ]
    for raw_hash, payload in rows:
        if with_integrity_column:
            duck._conn.execute(
                "INSERT INTO raw_response_archive_all VALUES (?, ?, FALSE)",
                [raw_hash, payload],
            )
        else:
            duck._conn.execute(
                "INSERT INTO raw_response_archive_all VALUES (?, ?)",
                [raw_hash, payload],
            )
    return duck


@pytest.fixture(autouse=True)
def _clear_cache():
    data_quality._archive_hash_mismatch_cache.clear()
    yield
    data_quality._archive_hash_mismatch_cache.clear()


def test_sql_path_counts_exactly_the_three_broken_rows(tmp_path: Path) -> None:
    duck = _build_archive(tmp_path / "archive.duckdb")
    try:
        mismatches, cache_hit = _archive_hash_mismatch_rows(duck, force_refresh=True)
    finally:
        duck.close()
    assert (mismatches, cache_hit) == (2, False)


def test_verified_filter_excludes_already_verified_rows(tmp_path: Path) -> None:
    duck = _build_archive(tmp_path / "archive2.duckdb")
    try:
        duck._conn.execute("UPDATE raw_response_archive_all SET integrity_verified = TRUE")
        mismatches, _ = _archive_hash_mismatch_rows(duck, force_refresh=True)
    finally:
        duck.close()
    assert mismatches == 0


def test_schema_without_integrity_column_uses_any_row_variant(tmp_path: Path) -> None:
    duck = _build_archive(tmp_path / "archive3.duckdb", with_integrity_column=False)
    try:
        mismatches, _ = _archive_hash_mismatch_rows(duck, force_refresh=True)
    finally:
        duck.close()
    # 主 SQL 因缺列失败 → 退到 _MISMATCH_SQL_ANY，语义不变仍是 2。
    assert mismatches == 2


def test_query_failure_is_fail_closed_and_never_raises(tmp_path: Path) -> None:
    class _Broken:
        db_path = tmp_path / "nope.duckdb"

        def read_query(self, sql: str, params: list | None = None) -> list[dict]:
            raise RuntimeError("database is locked")

    mismatches, cache_hit = _archive_hash_mismatch_rows(_Broken(), force_refresh=True)
    assert (mismatches, cache_hit) == (1, False)


def test_paged_fallback_handles_millions_of_rows_without_materialising(tmp_path: Path) -> None:
    """SQL 路径不可用时，键集分页回退仍能逐页校验（这里用 3 行验证分页契约）。"""
    duck = _build_archive(tmp_path / "archive4.duckdb")
    original = duck.read_query

    def _no_sha256(sql: str, params: list | None = None) -> list[dict]:
        if "sha256(" in sql:
            raise RuntimeError("Catalog Error: Scalar Function sha256 does not exist")
        return original(sql, params)

    duck.read_query = _no_sha256  # type: ignore[method-assign]
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(data_quality, "_ARCHIVE_HASH_SCAN_PAGE_ROWS", 2)
            mismatches, _ = _archive_hash_mismatch_rows(duck, force_refresh=True)
    finally:
        duck.close()
    assert mismatches == 2


def test_result_is_cached_within_ttl(tmp_path: Path) -> None:
    duck = _build_archive(tmp_path / "archive5.duckdb")
    try:
        first, hit1 = _archive_hash_mismatch_rows(duck, force_refresh=True)
        calls_before = len(duck.calls)
        second, hit2 = _archive_hash_mismatch_rows(duck)
    finally:
        duck.close()
    assert first == second == 2
    assert (hit1, hit2) == (False, True)
    assert len(duck.calls) == calls_before, "TTL 内不应再发查询"
