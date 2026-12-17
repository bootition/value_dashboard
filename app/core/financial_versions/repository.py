"""字段级财报版本仓的读写仓库（DuckDB / schema v51）。

公开入口
--------
* :func:`record_versions` — 追加字段级版本（幂等；不碰三张最新值投影表）。
* :func:`as_of_versions` — 按 cutoff 返回每个字段「当时可见」的最新版本。
* :func:`latest_versions` — 当前视图：不限制 ``available_at``，每个字段取最新。
* :func:`get_field_history` — 某股票/报告期/字段的全部版本（按 PIT 次序升序）。
* :func:`list_revision_events` — 公告更正事件。
* :func:`apply_current_projection` — 显式把最新版本投影回三张表的目标字段
  （只 UPDATE 有变化的数值列；默认导入路径不调用它）。

实现约定
--------
* 排序（新 → 旧）：``available_at`` → ``source_version_order`` →
  ``announcement_date``（NULL 最后）→ ``ingested_at`` → ``version_key``。
  不同时点的版本由 available_at 决定；同一时点由调用方给出的源版本次序决定。
* 幂等：``version_key`` 是内容指纹，``INSERT ... ON CONFLICT (version_key) DO
  NOTHING RETURNING version_key`` 判断是否真的新增；事件表用 ``event_key`` 同理。
* v50 起不建二级索引：以上查询都是小表扫描；不在这里 ``CREATE INDEX``。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from app.core.financial_period import CN_TZ, cn_now
from app.core.financial_versions.models import (
    _FIELD_RE,
    DEFAULT_STATEMENT_SCOPE,
    EVENT_TABLE,
    REVISION_EVENT_KINDS,
    STATEMENTS,
    VERSION_TABLE,
    FinancialVersionInput,
    FinancialVersionRecord,
    ProjectionResult,
    ResolvedFinancialVersion,
    RevisionEventRecord,
    VersionImportResult,
    _clean_optional_text,
    _coerce_date,
    _to_beijing_naive,
    build_event_key,
    normalize_cutoff,
    normalize_stock_code,
    resolve_version,
)
from app.core.storage.duckdb_store import DuckDBStore

_VERSION_COLUMNS: tuple[str, ...] = (
    "version_key",
    "stock_code",
    "source_symbol",
    "statement",
    "report_date",
    "statement_scope",
    "field_name",
    "period_start",
    "period_end",
    "value",
    "unit",
    "announcement_id",
    "announcement_date",
    "available_at",
    "available_precision",
    "ingested_at",
    "source",
    "source_version_order",
    "revision_kind",
    "previous_version_key",
    "raw_evidence_hash",
    "raw_evidence_ref",
    "normalization_rule",
    "pit_certified",
)

_EVENT_COLUMNS: tuple[str, ...] = (
    "event_key",
    "stock_code",
    "statement",
    "report_date",
    "statement_scope",
    "field_name",
    "announcement_id",
    "announcement_date",
    "available_at",
    "previous_version_key",
    "new_version_key",
    "revision_kind",
    "reason",
    "evidence_ref",
    "recorded_at",
)

#: 版本排序（新 → 旧），也是 as-of 的「最新」判据。
_PIT_ORDER_DESC = (
    "v.available_at DESC, v.source_version_order DESC, "
    "v.announcement_date DESC NULLS LAST, v.ingested_at DESC, v.version_key DESC"
)
_HISTORY_ORDER_ASC = (
    "available_at ASC, source_version_order ASC, announcement_date ASC NULLS FIRST, "
    "ingested_at ASC, version_key ASC"
)

#: 可写进三张最新值投影表的数值列类型（防止把 DOUBLE 版本写进 JSON 列）。
_NUMERIC_DATA_TYPES = frozenset({"DOUBLE", "FLOAT", "REAL"})


def _now_beijing_naive() -> datetime:
    """当前北京时间（naive），与库内 TIMESTAMP 口径一致。AGENTS R5：只走 cn_now。"""
    return cn_now().astimezone(CN_TZ).replace(tzinfo=None)


def _ingest_timestamp(ingested_at: datetime | str | None) -> datetime:
    if ingested_at is None:
        return _now_beijing_naive()
    return _to_beijing_naive(ingested_at, label="ingested_at")


def _resolved_order(
    version: ResolvedFinancialVersion, ingested_at: datetime
) -> tuple[datetime, int, date, datetime, str]:
    """新版本在 PIT 次序里的完整次序元组（与 SQL 的 DESC 排序一一对应）。"""
    return (
        version.available_at,
        version.source_version_order,
        version.announcement_date or date.min,
        ingested_at,
        version.version_key,
    )


def _row_order(row: Any) -> tuple[datetime, int, date, datetime, str]:
    """已有版本行的次序元组；``row`` 为 DuckDB 原始 tuple（列顺序见下）。"""
    return (
        row[1],
        int(row[2]),
        row[3] or date.min,
        row[4],
        row[0],
    )


def _resolve_previous_key(
    connection: Any,
    version: ResolvedFinancialVersion,
    ingested_at: datetime,
) -> str | None:
    """确定同字段「上一版本」：显式给的优先（须存在且同一字段身份），否则自动找。"""
    identity = (
        version.stock_code,
        version.statement,
        version.report_date,
        version.statement_scope,
        version.field_name,
    )
    if version.previous_version_key is not None:
        row = connection.execute(
            f"SELECT stock_code, statement, report_date, statement_scope, field_name "
            f"FROM {VERSION_TABLE} WHERE version_key = ?",
            [version.previous_version_key],
        ).fetchone()
        if row is None:
            raise ValueError(
                f"previous_version_key 不存在: {version.previous_version_key!r}"
            )
        if tuple(row) != identity:
            raise ValueError(
                "previous_version_key 指向的版本不属于同一字段身份: "
                f"{tuple(row)} != {identity}"
            )
        return version.previous_version_key

    rows = connection.execute(
        f"""
        SELECT version_key, available_at, source_version_order, announcement_date, ingested_at
        FROM {VERSION_TABLE}
        WHERE stock_code = ? AND statement = ? AND report_date = ?
          AND statement_scope = ? AND field_name = ?
        """,
        list(identity),
    ).fetchall()
    new_order = _resolved_order(version, ingested_at)
    prior = [row for row in rows if _row_order(row) < new_order]
    if not prior:
        return None
    return str(max(prior, key=_row_order)[0])


def _fetch_existing_keys(connection: Any, keys: Iterable[str]) -> set[str]:
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return set()
    placeholders = ", ".join("?" for _ in wanted)
    rows = connection.execute(
        f"SELECT version_key FROM {VERSION_TABLE} WHERE version_key IN ({placeholders})",
        wanted,
    ).fetchall()
    return {str(row[0]) for row in rows}


def _sorted_resolved(
    versions: Iterable[FinancialVersionInput],
    *,
    trading_dates: Iterable[date | str] | None,
) -> list[ResolvedFinancialVersion]:
    resolved = [resolve_version(version, trading_dates=trading_dates) for version in versions]
    # 同一批内先处理更早的版本，后处理更正，previous_version_key 才能落在先插入的行上。
    resolved.sort(
        key=lambda v: (
            v.available_at,
            v.source_version_order,
            v.announcement_date or date.min,
            v.version_key,
        )
    )
    return resolved


def _record_resolved_in_connection(
    connection: Any,
    resolved: list[ResolvedFinancialVersion],
    ingest_ts: datetime,
) -> VersionImportResult:
    """已 resolve 的版本写入给定事务连接（唯一实现；两个入口共用）。"""
    inserted_keys: list[str] = []
    existing_keys: list[str] = []
    inserted_events: list[str] = []
    seen_batch: set[str] = set()

    already_in_db = _fetch_existing_keys(connection, [v.version_key for v in resolved])
    for version in resolved:
        if version.version_key in seen_batch:
            existing_keys.append(version.version_key)
            continue
        seen_batch.add(version.version_key)
        if version.version_key in already_in_db:
            existing_keys.append(version.version_key)
            continue

        previous_key = _resolve_previous_key(connection, version, ingest_ts)
        values = [
            version.version_key,
            version.stock_code,
            version.source_symbol,
            version.statement,
            version.report_date,
            version.statement_scope,
            version.field_name,
            version.period_start,
            version.period_end,
            version.value,
            version.unit,
            version.announcement_id,
            version.announcement_date,
            version.available_at,
            version.available_precision,
            ingest_ts,
            version.source,
            version.source_version_order,
            version.revision_kind,
            previous_key,
            version.raw_evidence_hash,
            version.raw_evidence_ref,
            version.normalization_rule,
            version.pit_certified,
        ]
        placeholders = ", ".join("?" for _ in _VERSION_COLUMNS)
        inserted = connection.execute(
            f"""
            INSERT INTO {VERSION_TABLE} ({", ".join(_VERSION_COLUMNS)})
            VALUES ({placeholders})
            ON CONFLICT (version_key) DO NOTHING
            RETURNING version_key
            """,
            values,
        ).fetchone()
        if inserted is None:  # 并发写者的同 key 已落库：仍按幂等跳过
            existing_keys.append(version.version_key)
            already_in_db.add(version.version_key)
            continue

        inserted_keys.append(version.version_key)
        already_in_db.add(version.version_key)

        if version.revision_kind in REVISION_EVENT_KINDS:
            event_key = build_event_key(
                stock_code=version.stock_code,
                statement=version.statement,
                report_date=version.report_date,
                statement_scope=version.statement_scope,
                field_name=version.field_name,
                announcement_id=version.announcement_id,
                new_version_key=version.version_key,
            )
            event_values = [
                event_key,
                version.stock_code,
                version.statement,
                version.report_date,
                version.statement_scope,
                version.field_name,
                version.announcement_id,
                version.announcement_date,
                version.available_at,
                previous_key,
                version.version_key,
                version.revision_kind,
                version.revision_reason,
                version.raw_evidence_ref,
                ingest_ts,
            ]
            placeholders = ", ".join("?" for _ in _EVENT_COLUMNS)
            event_inserted = connection.execute(
                f"""
                INSERT INTO {EVENT_TABLE} ({", ".join(_EVENT_COLUMNS)})
                VALUES ({placeholders})
                ON CONFLICT (event_key) DO NOTHING
                RETURNING event_key
                """,
                event_values,
            ).fetchone()
            if event_inserted is not None:
                inserted_events.append(event_key)

    return VersionImportResult(
        inserted_version_keys=tuple(inserted_keys),
        existing_version_keys=tuple(existing_keys),
        inserted_event_keys=tuple(inserted_events),
    )


def record_versions_in_connection(
    connection: Any,
    versions: Iterable[FinancialVersionInput],
    *,
    trading_dates: Iterable[date | str] | None = None,
    ingested_at: datetime | str | None = None,
) -> VersionImportResult:
    """在调用方持有的 DuckDB 事务连接里追加版本（不自行 BEGIN/COMMIT）。

    与 :func:`record_versions` 同一实现、同一幂等口径；供更新链把"主表 + 审计 +
    版本仓"放进同一个事务（版本写失败 → 主表/审计一起回滚）。
    """
    resolved = _sorted_resolved(versions, trading_dates=trading_dates)
    return _record_resolved_in_connection(
        connection, resolved, _ingest_timestamp(ingested_at),
    )


def record_versions(
    store: DuckDBStore,
    versions: Iterable[FinancialVersionInput],
    *,
    trading_dates: Iterable[date | str] | None = None,
    ingested_at: datetime | str | None = None,
) -> VersionImportResult:
    """追加一批字段级版本（幂等；**不修改**现有三张最新值投影表）。

    参数
    ----
    store : DuckDBStore
    versions : 可迭代的 :class:`FinancialVersionInput`
    trading_dates : 只有公告日期时的交易日历（``date``/ISO 字符串可迭代对象）；
        可见时间取公告日后的下一个交易日 00:00。显式 ``available_at`` 的版本不需要。
    ingested_at : 本批的系统导入时间；默认当前北京时间。只用于审计与同刻 tie-break，
        **不**参与 ``version_key``，也不会改写已存在版本的首次导入时间。

    幂等判定：同一 ``version_key`` 已存在 → 计入 ``existing_version_keys``，不新增行、
    不新增事件；同批重复出现的同一 key 也只算一次。已存在版本的字段不会更新
    （append-only）。
    """
    resolved = _sorted_resolved(versions, trading_dates=trading_dates)
    ingest_ts = _ingest_timestamp(ingested_at)
    with store.transaction() as connection:
        return _record_resolved_in_connection(connection, resolved, ingest_ts)


def _normalize_filter_fields(fields: Iterable[str] | None) -> list[str] | None:
    if fields is None:
        return None
    cleaned = [str(item).strip() for item in fields]
    for item in cleaned:
        if not _FIELD_RE.fullmatch(item):
            raise ValueError(f"fields 含非法字段名: {item!r}")
    return cleaned


def _normalize_filter_statement(statement: str | None) -> str | None:
    if statement is None:
        return None
    text = str(statement).strip().lower()
    if text not in STATEMENTS:
        raise ValueError(f"statement 必须是 {STATEMENTS} 之一，收到 {statement!r}")
    return text


def _normalize_filter_scope(statement_scope: str | None) -> str | None:
    if statement_scope is None:
        return None
    return _clean_optional_text(statement_scope)


def as_of_versions(
    store: DuckDBStore,
    cutoff: date | datetime | str | None,
    *,
    stock_code: str | None = None,
    statement: str | None = None,
    report_date: date | datetime | str | None = None,
    statement_scope: str | None = None,
    fields: Iterable[str] | None = None,
    certified_only: bool = False,
) -> list[FinancialVersionRecord]:
    """PIT 查询：只取 ``available_at <= cutoff`` 的版本，按字段选当时最新一版。

    - ``cutoff`` 为 ``None`` 时等价于 :func:`latest_versions`（当前视图）；
    - 同一字段身份 = (stock_code, statement, report_date, statement_scope, field_name)；
    - 不同字段互不影响：只改利息费用的更正不会把其它科目的公告时间/值带过去；
    - 返回按 (stock_code, statement, report_date, statement_scope, field_name) 升序。
    """
    normalized_cutoff = normalize_cutoff(cutoff)
    code = normalize_stock_code(stock_code) if stock_code is not None else None
    stmt = _normalize_filter_statement(statement)
    rd = _coerce_date(report_date, label="report_date") if report_date is not None else None
    scope = _normalize_filter_scope(statement_scope)
    field_list = _normalize_filter_fields(fields)
    if field_list is not None and not field_list:
        return []

    conditions: list[str] = []
    params: list[Any] = []
    if normalized_cutoff is not None:
        conditions.append("v.available_at <= ?")
        params.append(normalized_cutoff)
    if code is not None:
        conditions.append("v.stock_code = ?")
        params.append(code)
    if stmt is not None:
        conditions.append("v.statement = ?")
        params.append(stmt)
    if rd is not None:
        conditions.append("v.report_date = ?")
        params.append(rd)
    if scope is not None:
        conditions.append("v.statement_scope = ?")
        params.append(scope)
    if field_list is not None:
        placeholders = ", ".join("?" for _ in field_list)
        conditions.append(f"v.field_name IN ({placeholders})")
        params.extend(field_list)
    if certified_only:
        conditions.append("v.pit_certified IS TRUE")

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"""
        SELECT * FROM (
            SELECT v.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY v.stock_code, v.statement, v.report_date,
                                    v.statement_scope, v.field_name
                       ORDER BY {_PIT_ORDER_DESC}
                   ) AS _pit_rank
            FROM {VERSION_TABLE} AS v
            {where_sql}
        ) AS ranked
        WHERE _pit_rank = 1
        ORDER BY stock_code, statement, report_date, statement_scope, field_name
    """
    rows = store.read_query(sql, params)
    return [FinancialVersionRecord.from_row(row) for row in rows]


def latest_versions(
    store: DuckDBStore,
    *,
    stock_code: str | None = None,
    statement: str | None = None,
    report_date: date | datetime | str | None = None,
    statement_scope: str | None = None,
    fields: Iterable[str] | None = None,
    certified_only: bool = False,
) -> list[FinancialVersionRecord]:
    """当前视图：不限制 ``available_at``，每个字段取当前已知最新版本。"""
    return as_of_versions(
        store,
        None,
        stock_code=stock_code,
        statement=statement,
        report_date=report_date,
        statement_scope=statement_scope,
        fields=fields,
        certified_only=certified_only,
    )


def get_field_history(
    store: DuckDBStore,
    stock_code: str,
    statement: str,
    report_date: date | datetime | str,
    field_name: str,
    *,
    statement_scope: str = DEFAULT_STATEMENT_SCOPE,
) -> list[FinancialVersionRecord]:
    """某股票/报表/报告期/字段的全部版本，按 PIT 次序**升序**（旧 → 新）。"""
    code = normalize_stock_code(stock_code)
    stmt = _normalize_filter_statement(statement)
    rd = _coerce_date(report_date, label="report_date")
    if not _FIELD_RE.fullmatch(str(field_name)):
        raise ValueError(f"非法 field_name: {field_name!r}")
    rows = store.read_query(
        f"""
        SELECT * FROM {VERSION_TABLE}
        WHERE stock_code = ? AND statement = ? AND report_date = ?
          AND statement_scope = ? AND field_name = ?
        ORDER BY {_HISTORY_ORDER_ASC}
        """,
        [code, stmt, rd, statement_scope, field_name],
    )
    return [FinancialVersionRecord.from_row(row) for row in rows]


def list_revision_events(
    store: DuckDBStore,
    *,
    stock_code: str | None = None,
    statement: str | None = None,
    report_date: date | datetime | str | None = None,
    field_name: str | None = None,
    announcement_id: str | None = None,
) -> list[RevisionEventRecord]:
    """公告更正事件（按 available_at、股票、字段、event_key 升序）。"""
    conditions: list[str] = []
    params: list[Any] = []
    if stock_code is not None:
        conditions.append("stock_code = ?")
        params.append(normalize_stock_code(stock_code))
    if statement is not None:
        conditions.append("statement = ?")
        params.append(_normalize_filter_statement(statement))
    if report_date is not None:
        conditions.append("report_date = ?")
        params.append(_coerce_date(report_date, label="report_date"))
    if field_name is not None:
        if not _FIELD_RE.fullmatch(str(field_name)):
            raise ValueError(f"非法 field_name: {field_name!r}")
        conditions.append("field_name = ?")
        params.append(field_name)
    if announcement_id is not None:
        conditions.append("announcement_id = ?")
        params.append(str(announcement_id).strip())
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = store.read_query(
        f"""
        SELECT * FROM {EVENT_TABLE}
        {where_sql}
        ORDER BY available_at, stock_code, field_name, event_key
        """,
        params,
    )
    return [RevisionEventRecord.from_row(row) for row in rows]


def _is_numeric_data_type(data_type: str) -> bool:
    upper = str(data_type).upper()
    return upper in _NUMERIC_DATA_TYPES or upper.startswith("DECIMAL")


def _values_equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return float(left) == float(right)


def apply_current_projection(
    store: DuckDBStore,
    *,
    stock_code: str,
    statement: str,
    report_date: date | datetime | str,
    field_names: Iterable[str] | None = None,
    statement_scope: str = DEFAULT_STATEMENT_SCOPE,
) -> ProjectionResult:
    """显式把最新版本投影回三张「最新值」表（仅 UPDATE，不 INSERT/DELETE）。

    * 只处理给定股票/报表/报告期/口径下**已有版本**的字段；默认全部，或由
      ``field_names`` 限定；
    * 只改目标数值列（``DOUBLE`` 类型），**不动**同行其他列/其他行/其他表；
    * 值没变的字段不 UPDATE（``updated_fields`` 只列真正变化的字段）；
    * 目标行必须已存在（版本仓不负责补齐整行其他列；缺行直接抛错）；
    * 只支持 ``statement_scope='consolidated'``（三张现有投影表没有 scope 列）。

    要让已有筛选/页面读到更正后的最新值，由调用方（init/update 集成）显式调用本函数；
    ``record_versions`` 自身绝不自动改三表。
    """
    code = normalize_stock_code(stock_code)
    stmt = _normalize_filter_statement(statement)
    rd = _coerce_date(report_date, label="report_date")
    if statement_scope != DEFAULT_STATEMENT_SCOPE:
        raise ValueError(
            "现有三张投影表只对应 consolidated 口径，"
            f"不支持 statement_scope={statement_scope!r}"
        )
    requested = _normalize_filter_fields(field_names)
    if requested is not None and not requested:
        raise ValueError("field_names 不能为空列表")
    if requested is not None and len(set(requested)) != len(requested):
        raise ValueError("field_names 含重复字段")

    versions = latest_versions(
        store,
        stock_code=code,
        statement=stmt,
        report_date=rd,
        statement_scope=statement_scope,
        fields=requested,
    )
    if not versions:
        raise ValueError(
            f"没有可投影的版本: stock_code={code!r}, statement={stmt!r}, "
            f"report_date={rd.isoformat()}, statement_scope={statement_scope!r}"
        )
    target_values: dict[str, float | None] = {
        version.field_name: version.value for version in versions
    }

    updated_fields: list[str] = []
    with store.transaction() as connection:
        column_rows = connection.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = ? ORDER BY ordinal_position",
            [stmt],
        ).fetchall()
        columns = {str(name): str(data_type) for name, data_type in column_rows}
        missing = [field for field in target_values if field not in columns]
        if missing:
            raise ValueError(
                f"{stmt} 表没有这些列，拒绝投影（字段名需映射到三表真实列）: {missing}"
            )
        non_numeric = [
            field for field in target_values if not _is_numeric_data_type(columns[field])
        ]
        if non_numeric:
            raise ValueError(
                f"{stmt} 的这些列不是数值列，拒绝写入: {non_numeric}"
            )
        protected = [field for field in target_values if field in {"stock_code", "report_date"}]
        if protected:
            raise ValueError(f"不允许投影主键列: {protected}")

        row_exists = connection.execute(
            f"SELECT 1 FROM {stmt} WHERE stock_code = ? AND report_date = ?",
            [code, rd],
        ).fetchone()
        if row_exists is None:
            raise ValueError(
                f"{stmt} 缺少目标行 (stock_code={code!r}, report_date={rd.isoformat()})；"
                "版本导入不会自动建投影行，请先补齐基础行"
            )

        field_order = [version.field_name for version in versions]
        select_sql = ", ".join(f'"{field}"' for field in field_order)
        current_row = connection.execute(
            f"SELECT {select_sql} FROM {stmt} WHERE stock_code = ? AND report_date = ?",
            [code, rd],
        ).fetchone()
        current_values = dict(zip(field_order, current_row, strict=True))

        for field in field_order:
            if _values_equal(current_values[field], target_values[field]):
                continue
            connection.execute(
                f'UPDATE {stmt} SET "{field}" = ? WHERE stock_code = ? AND report_date = ?',
                [target_values[field], code, rd],
            )
            updated_fields.append(field)

        verify_row = connection.execute(
            f"SELECT {select_sql} FROM {stmt} WHERE stock_code = ? AND report_date = ?",
            [code, rd],
        ).fetchone()
        verify_values = dict(zip(field_order, verify_row, strict=True))
        mismatched = [
            field for field in field_order
            if not _values_equal(verify_values[field], target_values[field])
        ]
        if mismatched:
            raise RuntimeError(f"投影写后校验失败（将回滚）: {mismatched}")

    return ProjectionResult(
        stock_code=code,
        statement=stmt,
        report_date=rd,
        updated_fields=tuple(updated_fields),
        values=target_values,
    )
