---
title: 运行期硬约束知识库（Ops Knowledge Base）
status: approved
category: runbooks
created: 2026-09-01
last-reviewed: 2026-12-29
supersedes: null
---

# 运行期硬约束知识库（Ops Knowledge Base）

> **本文件是什么**：把散落在 100+ 份事件报告（reports/）与历史会话里的**运行期硬约束**集中显性化。
> **为什么存在**：这些约束此前只存在于"当时那份报告"里，新会话/新维护者必须翻几十份报告才能拼全；很多知识在会话结束后就变成隐性知识（例如"12GB 的实验库为什么不敢删"）。
> **如何使用**：遇到任何运维/数据/环境问题，先查本文件；本文件是这些约束的**唯一常驻入口**。
> **更新规则**：对话中确认任何新的硬约束/环境事实/保留期限，必须在本文件登记（见 AGENTS.md「隐性知识回写规则」）。
> 关联：`docs/decisions/02_TECH_CONSTRAINTS.md`（PRD 产品/技术规格约束，本文件不重复）；`docs/STATUS.md`（当前状态唯一权威）。

---

## 1. 环境与启动

| # | 约束 | 依据 |
|---|---|---|
| E1 | 仅 Windows 中文个人桌面 + Chrome/Edge，localhost 使用，无公网、无多用户 | PRD §3.1 |
| E2 | 本机：Win11 家庭版 / 32GB RAM / RTX 5070 Laptop 8GB / Ryzen 9 7845HX / C 盘空间紧张（模型装 D 盘） | 用户环境 |
| E3 | **数据路径必须用项目 venv**：`vd.bat`/`start.bat` 优先 `.venv\Scripts\python.exe`；`uv sync --locked` 默认**不含 extras**，必须 `uv sync --locked --all-extras`（akshare 1.18.81 / baostock / easy-tdx），否则数据源模块缺失 | reports/77 N1 |
| E4 | 系统 Python 的 akshare 1.18.64 有缺陷（SECUCODE 无归一化、pageSize=20 截断历史），**禁止**用于数据路径 | reports/75 |
| E5 | ruff 规则集**必须显式锁定**传统集（pyproject.toml `[tool.ruff.lint] select`）；ruff 0.16 默认扩展集会爆 500+ 存量违规 | reports/77 N2 |
| E6 | Git push 默认走代理 `127.0.0.1:10808`（git 全局 URL 级 http proxy）；代理不可用时可用 `git -c http.https://github.com.proxy= -c https.https://github.com.proxy= push origin <branch>` 临时直连（2026-09-01 验证成功）。网络变更后需重新确认 | AGENTS.md；2026-09-01 实测 |
| E7 | **DuckDB 连接配置统一且禁止同进程混配**：`config/default.yaml` 现在统一为 `database.duckdb_memory_limit=8GB`、`duckdb_threads=2`、`duckdb_preserve_insertion_order=false`；Web 服务进程内**禁止**再调用 `DuckDBStore.memory_limit()` 制造差异配置（DuckDB 会报 different-configuration，普通请求重试约 28s 后 500/503）。`memory_limit()` 只允许专用子进程/CLI 维护任务使用。`VD_DUCKDB_MEMORY_LIMIT` 环境变量仍是运维逃生口 | reports/104；config；duckdb_store.py |

## 2. 数据源约束与限速

| # | 约束 | 依据 |
|---|---|---|
| S1 | 东财 push2/push2his 曾于 2026-08 被封；2026-09-02 单请求探测已恢复（HTTP 200）。价格主链当前仍为腾讯/BaoStock/TDX；若要切回东财，先限速 ≤2 req/s、并发 ≤5 观察 | reports/61；reports/103 |
| S2 | **北交所（920xxx）不请求东财**：无交叉源且异常会触发 cninfo_capital 熔断殃及沪深；如实记 empty（`no_cross_source:bse`），不入 retry | reports/75 |
| S3 | 东财交叉核验安全组合：**批 50 + 批间冷却 30-60s**；`update_many` 连续 8 次交叉错误 / 16 次空响应中止保护 | reports/75 |
| S4 | CNINFO 风控冷却：股本链约 4,700 只由自动更新有界续传，勿手动批量触发 | reports/74 |
| S5 | CNINFO 公告接口**每页固定 30 条**，pageNum>100 重复第 1 页——分页判断必须用实际 30 条 | reports/84/中报修复 |
| S6 | CNINFO 分红适配器 **ex_date 主源恒空**（公告接口不提供该字段，死代码保留至 M8 PDF 解析阶段）；回退链 akshare/baostock 提供 ex_date 可用 | reports/61 §3.2；manager.py |
| S7 | 源级限速（秒/请求）：cninfo 1.5、akshare_eastmoney 0.5、tdx 0.2、baostock 0.8、tencent 0.2、sina 0.35、eastmoney_f10 0.5 | config/default.yaml |
| S8 | CSRC 行业分类：**只取证监会标准**，显式 `start_date=19900101`、`end_date=今天`；源无分类如实 NULL + `missing_list(csrc_industry)`，禁止混用巨潮/申万/中证 | reports/86 |
| S9 | 价格主链：腾讯（连接复用）→ baostock → tdx；连续流水线 `price_fetch_pipeline_depth=64` | config；update.py |
| S10 | **港股分红源**：`ak.stock_hk_dividend_payout_em` 底层为 `datacenter.eastmoney.com`（非 push2）；适配器 `eastmoney_hk_dividend` 硬限速 **0.5s/请求（≤2 req/s）**，逐股串行，禁止并发；`stock_zh_ah_spot()` 为映射快照源（单次请求，不属于 datacenter 限速面） | app/core/adapters/hk_dividend_adapter.py；2026-09-04 实测 |
| S18 | **价格更新默认禁止因"陈旧"整段重拉**：`update.incremental_window_days`（默认 30 天）只是陈旧阈值，整段重拉需显式 `update.price_full_refetch_on_stale=true`（数据修复用）。默认路径始终从本地最新日期增量补缺口。反例（2026-10-20）：停用 33 天后触发全市场 5,551 只 raw+qfq 全历史重拉，腾讯每只约 20 次分页请求 + 逐股 DELETE+INSERT，吞吐 148→6.2 只/分、ETA 14.7 小时 | reports/114；app/core/update.py |
| S19 | **TDX 逐股建连是分红/除权步骤的瓶颈**：`TdxClient.from_best_host` 实测 **5.02s/次**，同一会话内 xdxr 查询仅 0.02–0.16s。任何逐股调用 TDX 的批处理都必须改成"同批共用一次会话"（`update.market_actions_batch_size`，默认 50）：535 只可从约 76 分钟降到 5–8 分钟；失败要写 retry_list，否则会静默丢失 | reports/115；app/core/update.py |

## 3. DuckDB / 存储约束

| # | 约束 | 依据 |
|---|---|---|
| D1 | **单写者锁**：跨进程互斥（`app/core/storage/update_lock.py`）；所有 CLI 写命令必须经 `exclusive_update`；库层第二道 `_write_lock` | reports/84、92 |
| D2 | **DuckDB 1.5.5 同事务 `DROP INDEX`+`CREATE INDEX` bug**（`BoundIndex::CreateDeltaIndex` FATAL）：索引重建必须分事务（DROP 提交后再 CREATE）。**升级评估已作废（2026-11-22）**：v50 起库里已无二级索引（`DROPPED_SECONDARY_INDEXES` 全删且 `init_duckdb_schema()` 不再建），仓库里已无同事务 DROP+CREATE 的调用点 —— `drop_useless_secondary_indexes()` 只 DROP、一条一个事务；`reindex_table()` 逐条自动提交。**另需记住记账口径**：`drop_useless_secondary_indexes()` 是**条件记账**（返回值 `complete` 要求「目录读得到 + 无 failed + 无 remaining」，**没清干净就不写 `schema_migrations.version=50`**，`MAX(version)` 停在 49 → 下次启动必跑完整 init → **自动重试**），所以"v50 记账存在"本身=索引已清干净的证书，不能顺手无条件写 | reports/81 F1；v50 的依据是 2026-11-21 逐索引 A/B 实测＋同日对"机制解释"的纠正，**常驻条文只有** `app/core/storage/schema.py` v50 段注释与本节（`reports/151` 正文是"指标增量重算"，不含索引内容，勘误见其 §10 附录） |
| D3 | `raw_response_archive` 冷热分层（schema v16）：`history`（冷）+ `active`（小）+ 视图 `raw_response_archive_all`；冷核对走 hash 集合，不触碰 BLOB | reports/96 |
| D4 | lineage hash 集合（schema v17）：`raw_response_archive_valid_hash` + `raw_response_archive_partitions`（5GB / 10万行 / 31天自动轮转，计数器维护避免每次 SUM 全扫） | reports/102 |
| D5 | 当前 schema 版本：`DUCKDB_SCHEMA_VERSION = 48`、`SQLITE_SCHEMA_VERSION = 19`（app/core/storage/schema.py） | 代码 |
| D6 | `vd backup` 对 26GB BLOB 表须**分块导出**（raw_response_archive_history 5000 行分块），单次 COPY 会受内存限制 | reports/102 |
| D10 | `vd data auto-update status` 是**只读**命令（只查 SQLite，不打开 DuckDB）；其它 CLI 写命令在 schema 已最新时经 `skip_if_current=True` 跳过全量幂等 DDL，避免扫描 43GB BLOB 视图 OOM | reports/104 |
| D11 | 数据状态重量摘要：后台 stale-while-revalidate，TTL 300s；空闲期前端每 300s 拉一次，更新 running→finished 时前端主动立即刷新一次。全量构建仍约 19-23s，但不得阻塞或拒绝普通查询 | reports/104；data_status.py |
| D12 | **自动更新写连接窗口会阻塞 Web 查询**：DuckDB 单写者模型下，research_statistics 全量重建的发布阶段会持续持有写连接（2026-09-03 实测约 4-6 分钟），期间普通 K 线/详情/自选请求会等待或超时。这不是连接配置冲突；优化方向是分批可见发布或快照读，而不是调大超时硬扛。**2026-09-17 补充**：自动更新是独立子进程，其持锁期间 Web 进程**完全无法新建任何连接**（Windows 文件独占：`Cannot open file ... 另一个程序正在使用此文件` + `File is already open in <子进程 PID>`）；本次价格补抓 4732 只、约 66-98 只/分，仅 price 步骤约 70 分钟（整体 1.5-2h），期间只读能力完全依赖更新前预热缓存 | reports/104、reports/113；实测 |
| D13 | `source_audit` 冷热分离：日常 readiness/lineage 只扫热表 `source_audit`；历史排查查 `source_audit_all`。归档命令 `vd data source-audit-archive --before YYYY-MM-DD`，按 id keyset 分页，每批独立事务；正式库已归档 30,039,082 行（cutoff 2025-01-01） | reports/106；app/core/source_audit_archive.py |
| D24 | **价格表全量替换（`DELETE ... WHERE stock_code=?`）在正式库约 10s+/股**（两表各一次，1,700 万行 + ART 主键），是"整段重拉"模式下真正的瓶颈；正式库 20.2GB（2026-09-04 重建后 7.8GB）高水位继续被推高。数据修复模式请选收盘后执行并预留数小时；常规更新不得走该路径 | reports/114；py-spy 采样 |
| D25 | **读连接"外部锁"判定必须区分锁属主**：autoupdate 子进程持有 `.value-dashboard.update.lock` 时，其只读连接回退为读写连接会与 Web 进程的只读连接争用文件锁，Windows 报 "Cannot open file ... 另一个程序正在使用此文件"；旧逻辑因 `lock_active=true` 立即抛 `DuckDBReadLockedError`，导致 `_get_latest_financial_report_date` 返回 None（可能触发财务全量重拉）。现由 `update_lock_owned_by_current_process()` 判定属主并退避重试 | reports/115；duckdb_store.py |
| D14 | 分红融资比为 **A股流通股本口径**：`cumulative_dividend_amount` 用 `circ_shares` 优先，total_shares 中的 H 股不得混入；港股分红未采集即不计入、缺数据返回 NULL。600941 已修正为 34.7% | reports/106；calculator.py |
| D15 | 2026-09-04 离线重建后主库 7.8GB：`source_audit_archive`（30,039,082 行）与 `raw_response_archive_history` payload 均只存外部 Parquet（`D:\vd-cold-archive`），主库仅空表/元数据；旧库 `valuedashboard.duckdb.old-20260904013322` 保留回滚 | reports/107 |
| D16 | **总股本分红融资比暂不发布**：当前 `dividends`/`funding_events` 只有 A 股数据，用 total_shares（A+H）会出现 600941 825.9% 类错误；待港股分红与港股融资数据源接入后再增加全市场口径字段 | reports/107 |
| D17 | 外部冷 Parquet 分区规范：`D:\vd-cold-archive\partitioned` 下按 `year=YYYY` 目录，raw_response_archive_history 每 part ≤5,000 行，source_audit_archive 每 part ≤500,000 行；manifest 必须逐 part 记录 rows/sha256，迁移窗口下界必须携带上一游标，避免重复包含 | reports/109；scripts/repartition_cold_archive.py |
| D20 | **raw_response_archive 轮转记账修复（2026-09-04）**：旧 `_rotate_raw_archive_if_needed` 轮转后活跃 registry 行的 row_count/estimated_bytes/created_at 全部原样保留（UPDATE 打在尚不存在的 TS 名上 + 新行 ON CONFLICT DO NOTHING），5GB/10万行/31天 阈值一旦触发即**每次写入都轮转**；当日实锤 416 个单行 TS 表、同秒两次轮转同名表 Catalog Error 崩溃。修复：活跃行先改名为 TS 名并落终值→插入计数器归零的新活跃行（无 ON CONFLICT，异常让事务显式失败）；表名冲突时加序号。存量 416 表已合并为 `raw_response_archive_merged_20260904`（52,173 行/5.39GB） | reports/110；app/core/storage/duckdb_store.py；.planning/merge_runaway_partitions.py |
| D19 | **DuckDB 1.5.5 executemany 绑定 date/datetime 参数按 ~450KB/行 堆积事务内存**（1 万行实测峰值 4.4GB；全量 lineage 发布 24.5 万行直接 OOM 7.4GB）。修复范式：大批量写入带日期列的持久表一律走 pandas DataFrame `connection.register()` + 单条 `INSERT ... SELECT`（24.5 万行 0.3s/峰值 <100MB，2026-09-04 库副本复现验证）；小批量（≤数百行/批）仍可用 executemany。fetch_time 时区语义：`pd.to_datetime(..., utc=True).dt.tz_localize(None)` 落 naive UTC，与旧路径一致 | reports/110；app/core/indicators/calculator.py 2026-09-04 修复 |
| D18 | **港股分红域 `hk_dividends`（schema v20，2026-09-04）**：仅覆盖 `stock_zh_ah_spot()` 可映射的 A+H 公司（快照 203 条；按当前上市池实测映射 202 只：152 精确名 + 50 人工覆写，药明康德 H 02359 如实 unmatched）；A→HK 映射持久化在 `app/core/ah_hk_mapping.py`，禁止后缀剥离模糊猜映射（招商银行≠招商证券）。写路径只有 `vd data hk-dividends` + `_with_update_lock`，单股 DELETE→INSERT 原子替换；不触碰 stock_meta/indicator_snapshot/readiness，指标公式暂不修改。港股 IPO/配股/供股融资仍缺失，总市场分红融资比继续 BLOCK | reports/108 |
| D7 | **正式库 data/ 只读**：所有写操作必须经 CLI/维护脚本 + 单写者锁；S1 回归强制 `VD_ENV=test` + 正式库 SHA-256 指纹前后对比 | AGENTS.md；conftest.py |
| D8 | ✅ 回滚快照已按窗口删除（2026-09-02）：9-01 22:52 完整成功周期（job 124）通过观察；两硬链接 + sqlite pre-rebuild 已删除，释放约 50GB | reports/101、102；job_logs 124 |
| D9 | 重建/导出相关外部路径：新库构建 `D:\vd-rebuild-new-20260901`、Parquet 导出 `D:\vd-rebuild-export-20260901`、冷归档 `D:\vd-cold-archive` | reports/102 |
| D21 | **读锁降级缓存铁律（2026-09-17 事故后）**：① 写操作后禁止用裸 `TTLCache.invalidate()` 删除旧快照——默认 `keep_stale=True`，旧值置为过期回退，重算遇 `DuckDBReadLockedError` 时返回旧值；只有"结果本身不可用"（如全 error 快照）才 `keep_stale=False` 或用 `reject`。② 只读接口必须区分 SQLite 用户数据（预算/持仓/流水/设置，实时读、不缓存）与 DuckDB 派生数据（价格/估值/分位，可缓存 + stale 回退），否则一次写后刷新就会在更新窗口内 503。③ 未单独捕获 `DuckDBReadLockedError` 的接口由 `app/web/main.py` 全局处理器统一降级 503（`reason_code=duckdb_read_locked`） | reports/113；app/web/api/_ttl_cache.py、etf_strategy.py、index_dashboard.py |
| D22 | `_is_external_file_lock` 不能只看 `Cannot open file`：该文案对"拒绝访问/路径不可用"等永久性 IO 错误同样出现。只有 `另一个程序正在使用此文件` / `File is already open in`，或应用级更新锁文件确认存在时，才抛 `DuckDBReadLockedError` 立即降级；其余继续退避后如实报错 | reports/113；app/core/storage/duckdb_store.py |
| D23 | **已知未修口径缺陷（P2，2026-09-17 登记）**：`etf_fundamentals.market_cap_series` 与 `index_dashboard._all_a_valuation_series` 的历史市值 = 前复权收盘 × `stock_meta.total_shares`（当前股本），与既有 `share_capital_history` 逐日股本口径冲突（分红低估、增发高估历史市值）；**当前值正确、仅历史段待修**。修复前上述 10 年历史市值/分位曲线不得当结论使用 | reports/113 §6；schema.py:456-459、statistics.py |

## 4. 数据口径与隔离表设计意图

| # | 说明 | 依据 |
|---|---|---|
| Q1 | **quarantine 隔离表是设计内机制，不是垃圾**：`dividends_quarantine`（8,467 行不可核验 ex_date 如实隔离）、`source_audit_quarantine`（255 万行 `unsupported_legacy_lineage`，2026-07-28 批量隔离）、`fetch_batch_quarantine`、`raw_response_archive_quarantine` —— 清理前必须确认无恢复价值 | STATUS 缺口 #4；审计发现 |
| Q2 | 2026-03-31 前历史财务为 CSMAR 导入值，**无原始字节 lineage**（如实披露，不伪造） | STATUS 缺口 #2 |
| Q3 | 4 只新股（001232/301677/920038/920258）及 920305 免费源核心数据未形成，不进研究快照；银行/券商监管字段 90 只保持 NULL（不伪造） | STATUS 缺口 #2 |
| Q4 | 统计域 partial 构建为设计：新股/无价格股票如实无记录；输入指纹变化后原子重建 | reports/74 |
| Q5 | 单位元数据**单一来源**：后端 `/indicators` 下发 `unit`，前端消费换算（百分数字段不要自行 ÷100） | reports/81 F3 |
| Q6 | 筛选更新窗口口径：以最近原子完整快照为准并标注数据截至日期（方案 A 已实施） | reports/79；PRD SC8 |

## 5. 代码与门禁约束

| # | 约束 | 依据 |
|---|---|---|
| G1 | S1 隔离回归：`scripts/s1-pytest.ps1 tests/regression`；conftest 拒绝 `VD_FORMAL_ACK`、强制 `VD_ENV=test`；正式 data/ 树前后全量对比，delta 退出码 99 | AGENTS.md |
| G2 | 静态检查：`uv run --locked ruff check app tests/regression`；前端 `npm run lint / test / build` | AGENTS.md |
| G3 | 测试证据只放 `docs/evidence/evidence-s1/`（hash 目录）；`scripts/evidence/` 为运行期产物目录，**只允许刻意入库** | .gitignore；红队 P3 |
| G4 | 锁文件：`uv lock --locked` | AGENTS.md |
| G5 | 写操作面：Web 页面只读（DS3）；危险操作两段式确认（plan_id，15 分钟有效） | PRD CL10/CL11；02 |

| C-LOG | **长任务 CLI 必须自带 logging 配置**：`data auto-update run` 入口调用 `_configure_update_logging()` （INFO→stderr，行缓冲）。未配置时根 logger 只在 WARNING+ 经 lastResort 输出，更新过程的 INFO 日志全部丢失，`data/logs/auto-update-child.log` 会一直为空 | reports/114；app/cli/main.py |

| C-S1 | **S1 门禁固定开销 = 2 次 19GB 全量哈希**（before/after）。一轮 S1 只应跑一次并合并目标测试：每次捕获两遍全量哈希、wrapper/conftest 重复捕获、`.old-*` 41GB 回滚快照与 logs 全树哈希都会成倍放大开销（改前约 190–600GB/轮、8.5–13 分钟；现 2 次约 90s）。合成哨兵测试（test_hash_preservation）仍走真实哈希路径 | reports/115；scripts/s1-*.ps1、conftest.py |

## 6. Git 纪律（AGENTS.md 摘要）

- 会话结束前必须提交；里程碑完成立即提交；禁止跨主题打包；按主题拆分（docs/ feat/ fix/ chore/）
- **永不提交**：`data/`、`*.whl`、`app/web/static/assets/`、`tests/regression/<hash>/`、`docs/evidence/evidence-s0|s1/`、`_legacy/`、`.omo/`、`.opencode/`、`.planning/`、`frontend/test-results/`
- 每次提交后必须 `git push`（代理 127.0.0.1:10808）；push 前 `git fetch` 检查冲突；**push 失败必须如实告知**（不得谎报"已推送"）
- 重要基线打 tag 推送（如 `incident-2026-07-22`、`s1-path-isolation-archive-156dded`）

## 7. 已知技术债 / 待办（截至 2026-09-01）

| # | 事项 | 出处 |
|---|---|---|
| T1 | ✅ 已评估（2026-09-02）：本地/镜像最新可用版本仍为 1.5.5，无升级空间；维持分事务重建 workaround，待上游发布 >1.5.5 后复评 | reports/81；2026-09-02 核验 |
| T2 | ✅ 已关闭（2026-09-02）：`vd archive restore` + `restore_execute` 已实现（先验证 manifest/verified 记录再恢复全部热表），回归 5 passed | reports/102；代码核验 |
| T3 | ✅ 已关闭（2026-09-01）：`config/user.yaml` 骨架已创建，覆盖通道激活；只写需覆盖的键 | 体检修复 2026-09-01 |
| T4 | ✅ 核验路径已接入（2026-09-02）：`vd data quarantine-dividends-audit` 只读分类剩余隔离行（可恢复/重复/无候选/歧义/冲突）；实际修复仍走 `scripts/repair_dividend_ex_dates.py --yes` | STATUS 缺口 #4；代码核验 |
| T5 | ✅ 已探测（2026-09-02）：`vd data probe-eastmoney-push2` 实测 HTTP 200（600519 f43=129750），**push2 已解封**；如重新启用仍须 ≤2 req/s、并发 ≤5 | reports/103；实测 |
| T6 | ✅ 审计命令已接入（2026-09-02）：`vd screening audit-legacy-unit-rules` 列出受影响规则与字段；复核另存仍需用户操作 | reports/81；代码核验 |
| T7 | ✅ 已核验（2026-09-02）：`_unlink_with_retry` 重试 + 后台线程等待已就位；定向与完整收集通过 | reports/77；2026-09-02 测试 |
| T8 | ✅ 已核验（2026-09-02）：国债测试已改为动态对齐最新价格日；PDF 归档路径隔离测试定向通过 | STATUS；2026-09-02 测试 |
| T9 | ✅ 正常（2026-09-02 复核）：`vd backup` 对 `raw_response_archive_history` 默认 5000 行分块导出/恢复（`_BLOB_CHUNK_TABLES`） | STATUS；代码核验 |

## 8. 隐性知识回写规则（本文件的自我约束）

1. **对话中确认的任何新硬约束**（环境事实、数据源行为、保留期限、口径裁决）→ 当日登记到本文件对应章节，并更新 `last-reviewed`
2. **决策必须附着在决策物上**：代码/schema 级特殊设计（如 quarantine 表）在代码注释或本文件登记设计意图
3. **会话收尾清单**（每次会话结束前执行）：git commit → git push → 本文件/STATUS.md 知识提炼 → 删除实验产物（数据库副本、临时 CSV）
4. 引用本文件结论时标注：`docs/runbooks/ops-knowledge-base.md` + `last-reviewed: 2026-10-20`

## 9. 多指数 ERP 与 ETF 工作台新增约束（2026-09-05）

| # | 约束 | 出处 |
|---|---|---|
| S11 | 乐咕 `stock_index_pe_lg/pb_lg` 上游已改为**月末序列**（约 144~261 点，2005 至今）；沪深300 日度历史已留存正式库不回退；UI 标注 cadence=monthly | reports/111 探测 |
| S12 | 乐咕对连发请求敏感：约 4 个指数（8 次请求）后 csrf 页面解析失败（AttributeError 'NoneType'）；适配器限速 2s/请求，批量回填按逐指数 + 30s 冷却；自动更新宽基组需分日轮转，勿一次连打 12 个 | 2026-09-05 正式库回填实测 |
| S13 | 申万 `index_analysis_report` 直连：`page_size` 可给到 **50000**（3 页/11.8 万行）；单页 26~55s、3 并发墙钟约 56s；证书链不完整必须 `verify=False`；akshare 50/页路径禁用（2372 页×15s≈10h） | 2026-09-05 实测 |
| S14 | 同花顺 Financial-API Key 只存环境变量 `HITHINK_FINANCE_API_KEY`（用户级已 setx）；适配器必须用 **httpx**（akshare 会 monkeypatch requests.Session.request，`trust_env` 报 TypeError）；QDII（513130/159605）`track_index_pe_ttm_five_year_percentile` 上游恒 null → 如实 unavailable | reports/111 实测 |
| S15 | DuckDB 1.5.5 executemany 含 date/datetime 参数的病理内存问题同样适用于 `index_valuation` 批量写入（11.8 万行卡死）——>1 万行批量一律 pandas register + 单条 INSERT SELECT（D19 泛化） | reports/111 |
| S16 | S1 包装器 preflight 会冻结**本机全部 python 进程状态**：无关 python 服务（如 streamlit）运行/变化会导致"Python process state changed"或 tmp 清理 PermissionError 误报；跑 S1 前需停掉无关 python 应用 | reports/82 §5.4、2026-09-05 实测 |
| S17 | ETF 池三层（用户 2026-09-05 定稿）：industry=申万一级有工具的 26 个、strategy=红利/红利低波/央企红利/A500、market=沪深300/中证500/中证1000/**恒生科技**；无合适工具的申万行业不加入观察；`vd etf seed-pool --apply` 只插入缺失代码、不覆盖用户预算 | `app/core/etf_pool.py` |

## 10. 自动更新子进程崩溃与调度恢复（2026-10-30）

| # | 硬约束/事实 | 出处 |
|---|---|---|
| R1 | 更新子进程可能原生 fail-fast（2026-10-29 实测 `python.exe` + `ucrtbase.dll`，`0xc0000409`/BEX64），此时 Python logger 没有 traceback；排查必须同时看 Windows Application 事件 1000/1001 与 `auto-update-child.log` 最后时间戳。CLI 已启用 `faulthandler`，下次复现应落线程栈 | reports/116；WER AppCrash_python.exe_20261029 |
| R2 | 原生崩溃/控制台被关闭不会执行 `AutoUpdateController.run_once` 的 finally，`auto_update_state.current_stage` 与 `job_logs.status` 会永久停在 `running`。**锁文件是唯一活性权威**：无活锁 + 无进程内 child = 陈旧标记，必须先 `recover_interrupted_auto_update()` 结算，不能仅凭 DB stage 返回 `already_running` | reports/116；app/web/main.py、app/web/api/data_status.py |
| R3 | 启动维护必须**先启动收盘后 scheduler，再执行阻塞的首轮更新子进程**；否则首轮崩溃/挂死会让 scheduler 永远不启动，只能人工重启。`trigger_auto_update` 也必须用“child guard + 活锁”判重，而非只读持久化 stage | reports/116；app/web/main.py |
| R4 | `auto_update_is_due()` 除价格目标日外，还必须把 `retry_list` 中 `retry_count < max_retries` 且 `next_retry_at <= now` 的任务视为 due，否则价格一旦达标，失败任务只能等人工重启才会重试 | reports/116；app/web/main.py |
| R5 | 当前仍未覆盖“子进程活着但永久卡死”（活锁一直存在）；此类情形需要后续 heartbeat/watchdog 或人工处置 | reports/116 残留风险 |
| R6 | `snapshot_publish_gate` 的 90 天新股股本豁免按 `CURRENT_DATE` **滚动**：到期后若 `stock_meta.total_shares/circ_shares` 仍 NULL 即成为违规股。**2026-11-12 起门禁不再一票否决全市场**：`violation_count > max(50, 1% 上市数)` 才 `hard_block` 整批拒绝（怀疑系统性单位错乱），否则违规票进 `quarantined_codes` **逐股隔离**、其余照常发布（`partial + publish_gate_quarantined`，被隔离股旧行保留）。每日自动通道已接上：`_listing_info_gap_codes()` 含股本缺口，`_fetch_listing_info()` 对仍缺失者写 `missing_list(share_capital/source_incomplete)`。**仍然禁止绕过门禁或猜测股本**，补数据必须双源核验（`scripts/rebuild_share_capital.py`） | reports/117、reports/116；`docs/evidence/evidence-share-capital-26-20261112.json` |
| R7 | 价格管道 raw/qfq 成对失败时，旧 retry 在 `extra_json={}` 默认只补 raw，成功后删任务导致 qfq 永久停在旧日期。现价格失败登记 `{"adjust":"both"}`，无显式 adjust 的旧任务也按本地 max 成对增量刷新；只补单边的维护必须显式写 adjust | reports/116；`app/core/update.py::_retry_failed_tasks` |
| R8 | `raw_response_archive_all` 在不同轮转/重建路径下不一定有 `storage` 列；`data_quality` 不得依赖该列。空 payload 检查直接查 active 热表 `raw_response_archive`，否则 summary 每 5 分钟 503 而 readiness 实际为 true | reports/116；`app/core/data_quality.py` |
| R9 | 排查“数据未就绪”必须区分三件事：`minimum_data_readiness.ready`、`indicator_snapshot` 发布门禁、`/api/data-status/summary` 是否 200。2026-10-30 三者分别被 301677 股本、qfq 陈旧、archive 视图 schema 影响；只看页面或只看 auto-update stage 会误判 | reports/116 二次复查 |
| R10 | CNINFO 公告超过 100 页会递归按日期窗口补齐，但递归子查询未传 `progress_cb`；UI 可停在 `100/108` 而子进程仍每约 1.5s 请求。判定“自动更新停止”前必须核对 `auto-update-child.log` mtime 与 httpx 行，不能只看 UI 进度 | reports/116 残留风险 5 |
| R11 | 历史股本有界续传的进度必须由 `update_many()` 回传 done/total；`update_stock()` outcome 本身不含这两个字段，旧实现会让状态页恒显 0/0 | reports/116；app/core/capital.py |
| R12 | 侧边栏“数据就绪”= `minimum_data_readiness.ready` 质量门禁通过，不等于后台没有任务。设计上允许“数据就绪 + 自动更新中”并存；UI 必须同时展示 running 状态，避免把正常更新误判为异常 | reports/116；frontend/src/App.vue |

## 11. 2026-11-12 更新链与发布门禁修复新增约束

| # | 硬约束/事实 | 出处 |
|---|---|---|
| R13 | **lineage 判据按摘要形态，不按适配器白名单**：现行溯源约定是 64 位 SHA256；32 位小写十六进制即 MD5 时代形态，一律计入 `legacy_hash_rows`（如实披露、**不阻断**）；现代 64 位批次缺归档才是真断裂（`batch_archive_gap_rows` → `LINEAGE_INVALID`）。2026-11-12 实测 676,272 行 32 位 MD5 来自 CSMAR/东财历史回填批次，曾用 `adapter_version LIKE 'csmar-%'` 白名单，被 6 个东财批次证伪后收敛为形态判定 | reports/117；`app/core/data_quality.py` |
| R14 | `LINEAGE_INVALID` / `SNAPSHOT_STALE` 等命中 `_SNAPSHOT_BLOCKING_WARNINGS` 时，详情页/自选页**所有快照派生数值被置 null**、筛选 409。排查"页面一片空"必须先看 `warning_codes`，不要先怀疑前端 | reports/117；`app/core/data_quality.py::mask_untrusted_values` |
| R15 | `missing_count` 唯一口径是 `actionable_missing_count()`（`resolved_at IS NULL` 且可行动）。历史上 CLI/更新日志用裸 `COUNT(*)` 报 11,823、网页报 162，差两个数量级；新增统计入口必须复用该函数 | reports/117 |
| R16 | 指标发布门禁 `hard_block` 才会整批拒绝；`ready=True + quarantined_codes` 是**正常态**（逐股隔离）。同一政策也适用于 `minimum_data_not_ready`（输入缺口）：缺口 ≤ `max(50, 1%)` 时逐股排除并发布其余，超过阈值才整批拒绝。新增发布路径必须调用 `snapshot_publish_gate`、尊重 `quarantined_codes`/`missing_input_codes`，并通过 `preserve_codes` **保留被排除股票的上一代快照行** | reports/117；`app/core/indicators/calculator.py` |
| S20 | **适配器错误分类**：`SourceMetadata.error_kind ∈ {none, legal_empty, per_symbol_data_error, source_unsupported, source_unavailable, deadline, truncated_ok}`。只有 `source_unavailable` 计入熔断（未迁移适配器的"error 非空+空数据"兜底计入）；熔断桶 key 是 `adapter:data_type`，跨域互不影响；"源不支持/无数据"**不得写进 `error` 字符串**，改用 `skipped_codes`/`reason` | reports/117；`app/core/adapters/base.py`、`manager.py` |
| S21 | **沪市股本只能靠腾讯回填**：`ak.stock_info_sh_name_code()` 返回**没有**总股本/流通股本列（深交所清单有）。`_fetch_listing_info` 现对缺股本代码用 `qt.gtimg.cn` 字段 `[72]=流通`、`[73]=总股本` 回填（≤50/批，名称一致性 + `circ<=total` 双校验，失败保持 NULL）。沪市新股若长期 NULL，90 天豁免到期即触发门禁 | reports/117；`app/core/adapters/akshare_adapter.py` |
| S22 | **CNINFO 公告截断不再抛异常**：`announcement_general_max_pages` 截断时返回已抓数据 + `truncated=True/error_kind=truncated_ok`，窗口跨度 >1 天走日期二分；截断在 job 里是 `partial` 而非 failed。**分级口径**：财务/分红类别的截断 → `partial`；**general 全文列表的截断只进 `warnings`（带条数与窗口），不把整轮打成 partial**（`update.py` 的 `general_warnings` 段，否则每个公告量大日都 partial、`last_full_success_at` 永久冻结）。页上限 2026-11-22 起为 20 页/窗口（5→20，覆盖 vs 时间折中，边界=只影响非财务公告登记）。遗留事实：非财务公告域只覆盖"最近 3 天前若干页"，游标推进后不回补 | reports/117；`app/core/adapters/cninfo_adapter.py`、`app/core/update.py` |
| C-RETRY | `retry_list.error_kind`（schema v18）：`legal_empty → missing(source_empty)`、`source_unsupported → missing(source_unsupported)`、`skipped_codes` 同理，**一律不占重试次数**；耗尽时 `reason_code=retry_exhausted:<data_type>`。历史上 BSE/无分红新股会以"重试耗尽"的假名义永久进 missing_list，排查时先看 `error_kind` | reports/117；`app/core/update.py`、`app/core/storage/schema.py` |
| P-PRICE | 价格全历史响应改为**攒批单事务写**（8 只 / 20 万行 / 5s 三重上限，失败整批回滚后同一批 items 逐股回退，`try/finally` 收尾 flush）。除权窗口必须**按股票**计算（`xdxr.event_date >= 该股自身最新 raw/qfq 日期`），禁止全市场 `min()`——那会让一只陈旧股把全体拖进全历史重拉（2026-11-12：32→293 只、价格步骤 143 分钟） | reports/117；`app/core/update.py` |
| D26 | DuckDB `memory_limit/threads` 覆盖值必须是**进程级全局**，不能用 `ContextVar`：`ThreadPoolExecutor` 工作线程不继承 ContextVar，会回落 `database.*` 配置并触发 `Can't open a connection to same database file with a different configuration`。Web 进程仍禁止调用 `memory_limit()` | reports/117；`app/core/storage/duckdb_store.py` |
| O-READY | 启动就绪日志必须带 `warning_codes` + `missing_counts`；`GET /api/ready` 未就绪返回 **503**，`/api/health` 只表示进程活着。判断"数据能不能用"看 `/api/ready` 或 `/api/data-status/summary`，不要看 `/api/health` | reports/117；`app/web/main.py` |
| D27 | 隔离表 `INSERT ... SELECT x.*` 会因列序漂移（`ALTER TABLE ... ADD COLUMN storage`）把 BOOLEAN 写进 TIMESTAMP 而整条维护命令失败。所有 quarantine 表写入必须用 `INSERT ... BY NAME` | reports/117；`app/core/data_maintenance.py` |
| C-TZ | **UTC/CN 边界是复发型缺陷**：`data_refresh_state` 标记由 `_mark_refreshed()` 以 UTC ISO 写入、`calculated_at` 从 DuckDB 读回是**无时区**的本地（CN）时间戳。任何"今天/年龄/是否到期"的比较必须先把两边归一到 `CN_TZ`（`_marker_cn_date()`、`build_freshness_metadata()`）。旧实现直接用 `datetime.now(UTC).date()` 相减，北京 00:00–08:00 会差一天：凌晨重跑约 104s 的 universe 全量刷新、刚发布的快照显示 `snapshot_age_days=-1` | reports/117；`app/core/update.py`、`app/web/api/stock_detail.py` |
| O-READY2 | **探针必须同时验证“现在能读吗”与“值可信吗”**：`/api/ready` 只读 readiness 缓存会在更新持锁时假绿（2026-11-13 实测：ready=200 而 health/detail 503）。现为三道闸——真读 `SELECT 1`（`database_unavailable`）、`indicator_trust` 遮蔽（`snapshot_values_masked`）、陈旧度仅披露（`checked_at_age_seconds`/`stale`）。新增任何健康探针都必须自问：缓存会不会压过当前的不可用状态 | reports/118；`app/web/main.py::readiness_probe` |
| P-QFQ | **除权窗口不能用“日期比较”决定是否全量重拉 qfq**：事件晚于价格推进才写入 `xdxr` 时，`event_date >= 该股本地最新日` 恒假 → 前复权历史永久错配且不自愈。必须按“写入事实”触发：market_actions 做 xdxr 事件指纹 diff → 写入 `data_refresh_state.qfq_refetch_pending` → 下轮强制 `qfq start_date=None`，落库成功才清除 | reports/118；`app/core/update.py` |
| P-BATCH | 价格全历史攒批的时限判据必须是“距**上一次 add** 的空闲时间且 ≥2 只”，否则慢抓取（单只 28–635 s）下每次只攒到 1 只 → 退化成逐股事务（2026-11-13 实测 90.9% 落盘为 N=1）。`steps.prices.write_batch_sizes` 是真实批大小的唯一可信证据，不要只看“出现批量写入日志”就判定修复生效 | reports/118 |
| P-STATS | 统计域**逐股指纹不得包含全库聚合量**（如 `COUNT(*) ... WHERE verified`）：`capital_history` 每轮核验 20 只就会让全库计数变化 → 5,580 只指纹全部失效 → 每轮全量重建（实测 285–305 s/轮，占无缺口轮次 65–76%）。逐股输入用逐股聚合 | reports/118；`app/core/statistics.py::_stock_fingerprints` |
| C-STATUS2 | `partial` 的构成必须只含**真降级**：公告 general 窗口截断（设计取舍）不得计入 `truncated`，否则每轮 job 恒 partial、`last_full_success_at` 永久冻结。财务/分红类别截断仍应 partial | reports/118；`app/core/update.py::_announcement_step_result` |
| C-READY-T | readiness 与发布门禁必须共用同一阈值政策：门禁允许 `max(50, 1%)` 逐股隔离时，readiness 不得因 1 只缺口判死（假红）。`share_capital_policy` 字段如实披露 `gap_count/threshold/blocking/quarantined` | reports/118 |
| C-RETRY2 | 重试路径也必须看 `error_kind`：重新抓取若返回 `legal_empty`/`source_unsupported`，必须按真实原因写 `missing(source_empty/source_unsupported)` 并移出队列，**不得**继续递增 `retry_count` 直到`retry_exhausted`。新增数据域的重试分支同样要接 `_settle_non_retryable_error()` | reports/117；`app/core/update.py::_retry_failed_tasks` |

## 12. 2026-11-14 数据包价值兑现审查新增约束

| # | 硬约束/事实 | 出处 |
|---|---|---|
| D28 | **派生指标表不进自动更新 = 会在一个季度内变成死条件**：`indicator_ext` 由 `ExtendedIndicatorBuilder` 仅在 `vd data compute-extended-indicators` 中构建，`_run_incremental_update_flow` 无此步。筛选 SQL 按 `ex.report_date = s.report_date` **严格对齐**，所以 ext 一旦停在旧报告期，55 项扩展字段全部 NULL（2026-11-14 实测：join 只剩 3 只，`free_cash_flow>10亿` 返回 0 只）。新增任何"派生域"必须在同一轮里回答：谁触发重建、多久一次、覆盖率门禁怎么判 | reports/119；`app/core/indicators/extended.py`、`app/core/screening/engine.py` |
| D29 | **手工链清单 —— 已于 2026-11-14 全部接入 `_run_incremental_update_flow`（除 PDF）**：`cashflow_supplement` / `balance_sheet_ext` / `fixed_assets` / `deducted_profit` / `regulatory_metrics` / `indicator_ext` / `etf_prices` / `hk_dividends` 八个步骤，全部带 `data_refresh_state` 水位 + `_refresh_due` 到期判断 + 每轮上限（max_stocks/deadline）+ 失败隔离（只让自己 failed/partial，绝不影响 readiness）。**根因更正**：折旧摊销与报表补充科目的断更像是「续传判据写错」（有任意本源行就跳过，导致跑也白跑），不是单纯没人跑；判据已改为"本源最新报告期 < 目标最新报告期"并有回归测试。PDF 域仍无调度（`pdf_tasks` 恒 0） | reports/120 |
| D30 | **技术三指标依赖 qfq 尾部连续**：`period_return`/`annualized_volatility`/`max_drawdown` 用 `_trailing_contiguous_closes(qfq_close)`，收盘后 qfq 未跟上即整列 NULL，且**补齐后不会自动重算**。2026-11-14 实测覆盖率 17.8%（数据侧 5,578/5,585 只 qfq 完整）。修法：qfq 补成功后标记该股技术输入指纹失效 → 下一轮重算 | reports/119；`app/core/indicators/calculator.py` |
| D31 | **有息负债的"三项全非空"口径是缺陷**：`_calc_interest_bearing_debt` 要求 `short_term_loans`/`long_term_loans`/`bonds_payable` 全非空，而 `bonds_payable` 全市场仅 815 只非空（多数公司本就没有应付债券）→ `interest_bearing_debt` 与 `roic` 覆盖率 11.8%。正确口径：缺 `bonds_payable` 视为 0，只要短期/长期借款至少一项非空即可计算 | reports/119；`app/core/indicators/calculator.py::_calc_interest_bearing_debt` |
| D32 | ~~数据包文档硬编码~~ **已于 2026-11-14 修复（不再成立）**：`scripts/export_data_package.py` 的 README/SOURCES/KNOWN_ISSUES 改为**从本次导出实测结果渲染**（每表行数/列数/最新日期/覆盖率、滞后按交易日历换算、归档段越界自动报），`KNOWN_ISSUES` 常量已删除并有测试断言其不存在；新增 `--verify --pkg` 对账模式（文件完整性 + 逐表行数漂移 + as_of 分域漂移，退出码 0/2/1）。**当前规则：包内每个数字必须来自实测，不许手写常量；每次重导出后跑一次 `--verify` 必须返回 0** | reports/119/120；`scripts/export_data_package.py`；`tests/regression/test_data_package_export.py` |
| D33 | **旧缺口已变化（2026-12-16复核）**：早期原始 `.dta` 元数据未导入，但当前 `industry_history` 已收 `Indcd/Indnme`、`report_metadata` 已收 `Typrep/IfCorrect/DeclareDate`。这仍不等于完整 PIT：三表数值只有每股票/期一份，CSMAR C17 也只有单期单行的最终快照。`Indcd1` 属另一分类体系，不得与已停止更新的证监会口径直接续接；当前门禁和新事实见 §63 D-PIT-02 / D-INDUSTRY-01 | reports/119（早期发现）；reports/122、reports/211（当前复核）；`app/core/industry_history.py` |

| D34 | **人工审查结论必须固化成可复跑的 asset health 规则**：`app/core/quality/asset_health.py` 12 条规则（`EXT_PERIOD_MISMATCH`/`FIELD_COVERAGE_LOW`/`FIELD_COVERAGE_DROP`/`MANUAL_CHAIN_STALE`/`SNAPSHOT_PERIOD_GAP`/`STATIC_TABLE_STALE`/`PACKAGE_STALE`/`NULL_REASON_MISSING`/`CROSSCHECK_BELOW_THRESHOLD`/`SCHEMA_DDL_DRIFT`/`ZERO_REFERENCE_ASSET`/`DEDUCTED_PROFIT_GAP`），`vd data doctor` 一条命令跑完（`--fast` 3.5s / 全量 39s，其中跨域一致率核验占 35s）。**新 code 一律先做"披露型"警告，不得直接进 `_SNAPSHOT_BLOCKING_WARNINGS`**（否则一上线就全站遮蔽/筛选 409）；`min_domain_rows=100` 防止小库假 P1 | reports/120 |
| D35 | **筛选指标按"当前报告期实测覆盖率"动态放行**：`EXTENDED_SCREENING_READY` 是静态集合，挡不住数据腐化（2026-11 的 P0 就是 ext 冻结一个月后 55 项全空）。`GET /api/screening/indicators` 现按 `indicator_ext` 最新期覆盖率过滤（阈值 `_EXTENDED_MIN_COVERAGE_PCT=50`），未达标进 `unavailable` 并在前端不展示。**新增任何上界面字段都必须走这条动态门**，静态白名单只作为"候选集" | reports/120；`app/web/api/screening.py` |
| D36 | **DuckDB 大批量写入禁用 `executemany`**（D19 的复发）：`indicator_null_reason` 首版用 2000 行/批 `executemany` + DATE 参数，在正式库上直接 `Fatal Python error: PyEval_SaveThread ... GIL released` 崩溃。已改为 `pandas.DataFrame → conn.register → 单条 INSERT ... SELECT ... ON CONFLICT`。**新增写路径一律用向量化范式**，单批 ≤ 10 万行为宜 | reports/120；`app/core/quality/null_reasons.py` |
| D37 | **空值原因表是稀疏的、按域整域刷新**：`indicator_null_reason` 只写"NULL 且原因已知"的单元格（2026-11-14 首次全量 102,818 行 / 66 个字段），6 类原因 `NOT_APPLICABLE / NOT_COMPUTED / SOURCE_EMPTY / NOT_DISPATCHED / INVALID_DENOMINATOR / MASKED_UNTRUSTED`。**数据修好后原因会随 `replace_scope` 整域清除**（扣非与固定资产两族在修复后自动归零），所以它不是"历史账本"而是"当前诊断"；判定不出时**宁可不写**，绝不猜 | reports/120；`app/core/quality/null_reasons.py`、`null_reason_sweeper.py` |

| D38 | **数据资产必须有"去向"，不是为了用而用**（reports/119 J2 裁决）：每张表/每个域三选一 —— ① 接上（有指标/界面读它）② 进冷库（`cold_archive_split.py` 导出 Parquet + 可回读视图）③ 退役（删）。零引用表登记在 `config/asset_reference.yaml`，**每季度 15 分钟过一遍**，看引用数是否变化、是否需要改去向。注意：不以"用户现在用不用"作为唯一判据，因为"不用"仍然在占主库、进数据包、写进说明书 | reports/119/120；`config/asset_reference.yaml` |
| D39 | **季报不可用的指标要明说，不能留空让人猜**（reports/120 J7）：三季报通常**不披露现金流量表补充资料**，东财只给经营现金流净额、不给折旧摊销明细 → `depreciation_amortization / ebitda / ev_ebitda / leverage_operating / leverage_total / ebitda_to_liabilities` 在 2026-09-30 覆盖率只有 0.1%（上期 99.9%）。处理：标 `SOURCE_EMPTY`（原因"该期补充资料未披露折旧摊销"）并由筛选覆盖率门（<50% 隐藏）拦截；**不要**用半年报折旧做年化去填季报（口径不同）。同类季节性字段还包括 `exchange_gain`（需单独确认源） | reports/120/121；`app/core/quality/null_reason_sweeper.py`、`app/web/api/screening.py` |

## 13. 2026-11-15 第二轮数据修复新增约束

| # | 硬约束/事实 | 出处 |
|---|---|---|
| D40 | **金融股三表必须显式传东财 `companyType`**（银行 3 / 保险 2 / 证券 1 / 通用 4）。不传或按通用模板取数时，东财 F10 对金融股返回空资产负债表或通用模板列，贷款/保险合同负债等专用科目全部取不到——2026-11-15 实测金融股池 119 只（银行 42 + 非银金融 77），补采前 `financial_sector_items` 只有 78 只 / 5,058 行且止于 2025-03-31。**为什么**：这不是限速或网络问题，是接口参数语义问题，重试多少次都拿不到数据 | reports/122 §2.10；`app/core/supplement.py`（`FINANCIAL_SECTOR` spec）、`scripts/fetch_financial_sector.py` |
| D41 | **`income_statement.exchange_gain` 是「公允价值变动收益」，不是「汇兑收益」**（CSMAR `B001301000` / 补充域 `FAIRVALUE_CHANGE_INCOME`）。新浪适配器曾把汇兑收益写进本列且只覆盖约 194 只，造成 2026-09-30 覆盖率假断崖 52.1%→3.5%（5,381 行被误判 `NOT_DISPATCHED`）。**为什么**：口径错会让"公允价值变动收益为零/异常"这类结论整条失真；按本列名直译成汇兑损益的读法一律作废 | reports/122 §4；`config/field_mapping/akshare.yaml:68`、`app/core/adapters/sina_adapter.py:135`、`scripts/fetch_exchange_gain.py` |
| D42 | **qfq 落后于 raw 必须触发强制重算**：价格步骤发现某股 `qfq 最新日 < raw 最新日` 时，必须写 `data_refresh_state['tech_recompute_pending']`，下一轮指标计算**无条件**把该股并入完整重算集合，重算成功后才移出；名单上限 **2,000 只** + TTL **3 天**，同一水位不重复入列。**为什么**：指标重算集合原本只认"本轮真正写入价格的股票"，qfq 补齐那天 raw 已是最新 → 该股永远进不了重算集合，技术三指标永久停在旧值（2026-11-14 实测 `annualized_volatility` 17.8%，手动重算一次即 99.6%） | reports/122 §2.2、reports/120 §5；`app/core/update.py:2372-2380` |
| D43 | **告警必须分级，坏字段必须"字段级遮蔽"而不是整站遮蔽或静默空集**：`asset_health` 每条规则带 `severity ∈ {block, disclose, inventory}`——只有 `block` 进 `level_counts`/`p1_codes`/`warning_codes`/`doctor` 退出码，`disclose` 只披露，`inventory` 是纯清单；结构性可空字段（PE/PCF/派息率/股息率/利差/商誉/杠杆）在白名单里只披露不报警；`block` 级中"某几个字段不可信"走 `indicator_trust()['masked_fields']` → `/api/screening/indicators` 把字段移入 `unavailable(reason=masked_untrusted)` → 引擎命中抛 `MaskedFieldError` = HTTP **409**。**为什么**：旧行为要么一上线就全站 409，要么静默返回空集让用户以为"筛出 0 只"；两者都比"明确告知这几个字段不可信"更坏 | reports/122 §2.3；`app/core/quality/asset_health.py:26-50,90-92`、`app/core/data_quality.py:1327-1374`、`app/core/screening/engine.py:90,976`、`app/web/api/screening.py:862` |
| D44 | **冷库 Parquet 的读写纪律（2026-11-15 已在正式库执行切换）**：**⚠️ 状态更新（2026-11-15 晚）：清单已从 16 张扩到 17 张且全部 `physical_switch: switched`，以 D50 为准；下面“16 张 / `csmar_risk_factors` pending”是同日中途状态，只作过程记录**。冷库 = `scripts/cold_archive_split.py` 导出的静态表 Parquet（**16 张 / 4,552,721 行 / 405.7 MB** ZSTD，`D:d-cold-archive-20261115`，manifest 记行数/sha256/日期范围/消费者）。`financial_sector_items` 因 2025Q2+ 仍在持续补采（2026-11-15 补 582 行）**移出冷库、保留主库物理表**。切换动作：`cold_archive_switch.py --create-views`（16 张表 `ALTER TABLE ... RENAME TO ...__cold_parked` + `CREATE VIEW ... read_parquet`）→ 验证 → `--drop-tables --yes`；现库内是 **16 个 VIEW + 0 张停车表**。**2026-11-15 晚些补登记：清单已从 16 张增至 17 张** —— `csmar_risk_factors`（67,193 行，域 `csmar_disclosure`，消费者 `scripts/export_data_package.py`）已写进 `config/cold_archive.yaml`，带 **`physical_switch: pending`**：已登记、照常导出，但主库仍是物理表（schema.py 里 DDL 还在，`--create-views` 会因残留 DDL 整体拒绝，这是有意的安全门）；导出 + 建视图 + 删表由主控在正式库按顺序执行，该表行数/体积**待导出后实测**。清单状态字段 `physical_switch` 由 `cold_archive_split.load_config()` 校验、由回归用例双向钉住（pending 必须有 DDL、switched 必须没有）。**两个必知坑**：① DuckDB 1.5.5 里**带索引的表不能 ALTER TABLE RENAME**（`Dependency Error: Cannot alter entry ... because there are entries that depend on it`）——必须先 `DROP INDEX`（脚本已内置 `_indexes_on`）；② `CREATE INDEX` / `ALTER TABLE` 打在视图上会抛错，而 `init_duckdb_schema()` 每次启动都跑，所以 DDL 删除清单必须按**收缩后的 16 张**重算（首版 52 处 = 17 表 + 34 索引 + 1 `ALTER`；现为 **49 处 = 16 表 + 32 索引 + 1 `ALTER`**）。其余纪律不变：`DELETE`/`INSERT` 型导入脚本写不进视图（已加 `cold_archive_guard` 退出码 6）；`DROP` **不会缩小** DuckDB 文件（收益等离线重建）；`--verify` 回读校验是回滚依据，parquet 保留即可用 `CREATE TABLE AS SELECT * FROM read_parquet(...)` 恢复。 | reports/122 §2.11；`scripts/cold_archive_switch.py`、`config/cold_archive.yaml` |
| D45 | **A+H 分市场口径只能用腾讯 qfq 的「最后一根」算"当前"值**：`hk_price_daily` 的末根（表列 `source='akshare_hk'`、行级 `upstream='tencent_qfq'`）= 真实收盘，可算当前市值/溢价/股息率；**禁止**用于任何历史时点口径（前复权序列随每次除权整体重算，历史点位不可比）。**为什么**：行情源只剩腾讯可用（东财 push2his 本机断连；新浪 50 s/只 → 203 只要 3 小时；腾讯 1,500 根/只、0.36 s/只、约 2 分钟跑完），而腾讯只提供前复权——把它当历史收盘用会得到错误的历史市值序列 | reports/122 §2.7；`app/core/adapters/hk_price_adapter.py`、`app/core/ah_metrics.py` |
| D46 | **分红除权日必须走结构化源，禁止再走 PDF 解析**（2026-11-15 裁决，取代 `reports/121` 的 PDF 方案）：巨潮 `akshare.stock_dividend_cninfo` 与东财 `akshare.stock_fhps_detail_em` 都**直接返回结构化日期**——巨潮给「股权登记日 / 除权日 / 派息日 / 每 10 股派息」（深历史到 1992-03-20），东财给「股权登记日 / 除权除息日 / 每股派息口径的现金分红比例」但字段更少、无派息日（用于交叉核对或主源不可用时兜底）。因此 `app/core/pdf/dividend_parser.py` + `scripts/resolve_dividend_ex_dates.py` 已**整体删除**，**不得再以任何形式下载公告 PDF 从正文抠日期**；`pypdf` 也不再需要（`pyproject.toml`/`uv.lock` 都不应加它）。**单位硬规则：两家返回的派息比例都是「每 10 股」，落库 `dividends.dividend_per_share` 必须 ÷10**（送股/转增比例同理 ÷10 换算成每股股数）。季度不可用字段见 D39。**为什么**：结构化源给的是官方口径字段，可追到 1992 年；PDF 正文解析要长期维护十几种真实行文形态、命中率仍是概率性的（`reports/121` 实测仅 74%），而单位忘记 ÷10 是 10 倍级数据错误且不会报错 | `reports/123`（结构化源）、`reports/121`（已 superseded）、`reports/122` §2.12；`scripts/fetch_dividend_history.py`、`akshare.stock_dividend_cninfo` / `stock_fhps_detail_em`、D39 |
| D47 | **本机 GIL 崩溃是环境事实，不是代码 bug**：Python 3.12 + 正式库上"长循环 + DuckDB 写入 + HTTP/sleep 混合"会触发 `Fatal Python error: PyEval_SaveThread ... GIL released` 直接杀进程（无 traceback、`try/except` 抓不到）。规避方式固定两条：① **分块/分批 + 抓取与写库分离**——逐块读取→解析→独立事务写（`scripts/import_industry_history.py --chunk-size 50000` 实测 259,035 行 7.2 s、356,728 行 7.8 s）；② 大批量写入一律 pandas `register` + 单条 `INSERT ... SELECT`（D19/D36），长抓取循环单独进程分批提交。**为什么**：一次全量导入若不分块，崩了就得从头再跑；且日志默认被流水线脚本清空，首轮失败原因可能直接丢失 | reports/120 §2.2/§5、reports/122 §2.13；`scripts/import_industry_history.py`、`app/core/industry_history.py:674`（`iter_dta_chunks`）、D19/D36 |

---

## 14. 2026-11-15 结构化分红源与冷库收官新增约束（reports/123）

| # | 硬约束/事实 | 出处 |
|---|---|---|
| D48 | **分红除权日只能走结构化源；两家派息比例都是「每 10 股」；退市股票源覆盖不到，删除前必须先查 `is_listed`**（源与单位的总则已在 D46 裁决，本篇补足“删除前必须查 `is_listed`”的判据与实测证据）。① **源**：巨潮 `akshare.stock_dividend_cninfo`（主源）直接给「股权登记日 / 除权日 / 派息日 / 每 10 股派息 / 送股 / 转增」，深历史可追到 **1992-03-20**（万科）、1993-03-22（方正科技）；东财 `akshare.stock_fhps_detail_em`（备用/交叉核对）字段更少、**无派息日**。`app/core/pdf/dividend_parser.py`、`scripts/resolve_dividend_ex_dates.py`、`tests/regression/test_dividend_pdf_parser.py` 已**整体删除**，**不得再以任何形式下载公告 PDF 从正文抠日期**，`pypdf` 也不再需要（见 D46）。② **单位**：两家的「派息比例 / 送股比例 / 转增比例」**都是每 10 股**，落库 `dividends.dividend_per_share` / `stock_dividend` / `transfer_share` **必须 ÷10**（唯一换算点 `scripts/apply_dividend_history.py::per_10_to_per_share`）。③ **删除纪律**：`deleted_empty`（源无分红记录）与 `deleted_fake` 的"报告期未命中"分支**只在 `stock_meta.is_listed = TRUE` 时**才允许执行；非在市/未知一律进 `kept_coverage_gap` 并改 `reason=source_coverage_gap`；`stock_meta` 读不到时按"全部未知"fail-closed（宁可不删）。**为什么**：结构化源给的是官方口径字段，而 PDF 正文解析要长期维护十几种真实行文形态、命中率只是概率（`reports/121` 实测 74%）；单位漏 ÷10 是 10 倍级数据错误且不会报错；**退市股"源里查不到"≠"没有分红"**——实测 8,467 行隔离记录里 **5,001 行**属已退市股票，反例 600087（`*ST 长油`）隔离区有 12 行真实派息（0.35/0.5/0.3…）而巨潮返回 0 行、东财直接抛异常，按空删除就真的把数据删没了 | `reports/123` §2–§3、§6①；`reports/121`（已 superseded）；`scripts/fetch_dividend_history.py`、`scripts/apply_dividend_history.py`、`tests/regression/test_dividend_history_structured.py` |
| D49 | **现金分红金额未知时绝不写 0**：源把「派息比例」留空（巨潮对 B 股常见）时，只允许回填**其它**空字段（公告日/送股/转增），金额字段一律不写；**插入也按 NULL 写**，绝不写 0。实测 **200541 2007-06-08**：巨潮派息比例 = `NaN`，但分红说明写着「10转增3股派5元」，库里 `dividend_per_share = 0.5` 是**真的**——若把未知当 0 覆盖，就把真值抹成 0。与"回填 NULL"通道的边界：金额通道不碰其它字段、回填通道不碰金额。**为什么**：0 会被下游当成"该期真的不分红"，`ttm_dividend_yield` / 派息率 / 分红融资比会整体偏低且**静默不报错**；本轮按此规则插入时现金口径未知按 NULL 写入 **18 行** | `reports/123` §3.2、§6②；`scripts/apply_dividend_history.py`（`per_10_to_per_share` 前后两处守卫）、`tests/regression/test_dividend_history_structured.py`（200541 实况用例） |
| D50 | **冷库"退役"≠ 删除：`cold_archive_state` + 恢复命令；17 张清单的唯一事实来源是 `config/cold_archive.yaml`**。现状（2026-11-15 收官）：**17 张全部 `physical_switch: switched`**，冷库包 `D:/vd-cold-archive-20261115-r17` = **17 张 / 4,619,914 行 / 411.4 MB**、`--verify-cold` 通过；库内 **17 个 `read_parquet` 视图 + 0 张停车表**（`csmar_fi_t1` 302,959 行、`csmar_risk_factors` 67,193 行仍可查）。退役登记：`config/asset_reference.yaml` 的 **11 条**零引用记录每条带 `cold_archive_state`（含恢复方式），文件头写明"**退役 = 迁冷库（Parquet + 视图），不是 `DROP TABLE`**"。恢复有两条路：`scripts/cold_archive_switch.py` 逆向（`DROP VIEW` + 把 `<表>__cold_parked` 改名回来）或 `CREATE TABLE <表> AS SELECT * FROM read_parquet('<冷库包>/<表>.parquet');`。清单纪律：**张数/表名/切换状态以 `config/cold_archive.yaml` 为唯一事实来源**（报告与 config 注释里的数字都会过期）；`physical_switch` 与 `schema.py` DDL 双向钉住（`pending` 必须有 DDL、`switched` 必须没有），新增表必须**先删 `schema.py` 的 DDL 再切**，否则 `--create-views` 整体 `EXIT_REFUSED`（有意的安全门）。**为什么**：这批表是"写路径永久关闭"的静态归档，退役的目的是把备份/哈希/重建成本移出主库，**不是**"可以删的垃圾"；清单一旦在两处各写一份就必然漂移——本轮 `config/asset_reference.yaml` 文件头就还留着"10 张已切换 / `csmar_risk_factors` pending"的旧表述（正文 `cold_archive_state` 已是 17 张口径）。另：`DROP` **不缩小** DuckDB 文件（高水位），且视图冻结**绝对路径**，搬冷库目录或离线重建后必须重跑 `--create-views` | `reports/123` §4；`config/cold_archive.yaml`、`config/asset_reference.yaml`、`scripts/cold_archive_switch.py`、`scripts/cold_archive_split.py`、`tests/regression/test_cold_archive_split.py` + `test_cold_archive_switch.py` |

---

## 15. 2026-11-16 ROCE 可研与 DSL 括号缺陷新增约束（reports/128）

| # | 硬约束/事实 | 出处 |
|---|---|---|
| C-DSL-PAREN | **DSL 复合表达式的括号在本轮之前根本不能用**：`grammar.lark` 的 `"(" expr ")"` 是 `primary` 的**未命名分支**，而 `_get_parser()` 用 `keep_all_tokens=True` → 该分支解析树含 `(`、`)` 两个 Token（3 个孩子）→ 语法里 `?primary` 的单孩子内联失效 → `Tree('primary')` 漏到上层。后果：`a / (b - c + d)`、`2 * (x + 1)` 在 `multiplicative()` 取 `.unit` 时抛 `AttributeError`（HTTP 500）；`(a + b) > 100` 在 `Validator._check_dimensions()` 同样崩；**绕过校验直接 codegen 会被兜底编译成字面量 `NULL` → 规则能保存、能运行、永远命中 0 只且不报错**。已修：`DSLTransformer.primary()` 解括号 + `CodeGen._gen_expr` 兜底由 `return "NULL"` 改为抛 `UnsupportedPeriodFunctionError`（fail-closed）+ `tests/regression/test_dsl_parenthesis.py` 12 用例。**为什么必须记住**：任何"带括号的复合指标写不出来"的报障都先看这条；且**测试里 `assert parse(...) is not None` 是假绿**（`Tree` 不是 `None`），断言必须用 `isinstance(..., ASTNode)` | `reports/128` §6.2；`app/core/dsl/parser.py`、`app/core/dsl/codegen.py`、`tests/regression/test_dsl_parenthesis.py`、`tests/regression/test_screening_config_limits.py` |
| D51 | **ROCE 口径定稿（2026-11-16 落地，schema v42，`reports/130`）**：**已动用资本 CE = 总资产 − 流动负债**（≡ 净营运资本 + **全部长期资产**，不是 `balance_sheet.fixed_assets`）、**不剔现金**、`EBIT = 利润总额 + 财务费用`、**只吃年报**、主指标 = **最近 5/10 个有效年报 ROCE 的中位数**（原书《我从达尔文那里学到的投资知识》第 2 章的「历史 ROCE」用法），门槛 20%。**三条实测判据（不是口味问题）**：① 只取 PPE 会漏油气资产/长期应收款——中国海油非流动资产 8,003 亿、`fixed_assets` 仅 85 亿，算出来 119% 压过茅台；② 按 `现金−债务` 全额剔现金会让白酒/家电分母穿零——格力已动用资本 −204 亿→+26 亿、ROCE −81%→4,405%，五粮液分母 −54 亿得 −7,194%；③ 三口径全市场对照只有 C 对得上原书标尺：A 中位 9.4%/≥20% 17.6%、B 12.1%/30.9%、**C 6.3%/5.9%**。**不设任何比例护栏**（用户裁决：极值不假、假的是数据源）；CE ≤ 0 时 ROCE 置 NULL 但 `ce` 原值必须保留，`status` 四态 `OK/INVALID_DENOMINATOR/MISSING_EBIT/NO_PRIOR_PERIOD`。正式库：`roce_history` 105,168 行（1989–2025）、快照覆盖 5,460/5,575 = 97.9%、≥20% 仅 309 只（5.5%）。**已知局限（不修）**：不含商誉（原书「先简化处理」）、分母含非经营长期资产、EBIT 用财务费用净额、新股可能只有 1 年年数（用 `roce_5y_years` 暴露） | `reports/130` §2–§5；`app/core/indicators/roce.py` |
| D52 | **字段名直译是本仓高发事故源，加总类公式落库前必须先跑恒等式自查**：`balance_sheet.fixed_assets` 是**固定资产净值（PPE）**，不是会计意义上的「固定资产」栏（= 非流动资产），也不是 `total_non_current_assets` 的别名。2026-11-16 的 ROCE 可研首版就栽在这里（`reports/128`，已 superseded）。**纪律**：任何「A + B = C」形态的复合指标，在写代码前先用真实数据验证恒等式（本次若先跑 `流动资产 + 非流动资产 = 总资产`，5 分钟即可发现映射错）；**比率类指标出现 −8,311%/+21,285% 这种量级时，先怀疑分母口径，不要先加护栏把锅甩给"公司特殊"**——护栏数量是指标口径好坏的体温计（3 条重护栏 → 5 条轻护栏 = 第二次才是真口径） | `reports/129` §1、§8；`reports/128`（superseded） |
| O-DSLEXPR | **不落库也能先算的临时口径**：期末口径 ROCE 可直接写成 DSL 表达式在筛选/自定义指标里用——`(income.total_profit@TTM + income.financial_expenses@TTM) / (balance.total_assets@LATEST - balance.total_current_liabilities@LATEST)`（实测全市场 5,393/5,575 非空、中位 4.5%；**注意**：`reports/128` 里那条含 `fixed_assets` 的写法已作废）。它**没有**平均分母、没有护栏、不区分金融业，只适合临时筛查，不能当作 ROCE 正式口径引用 | `reports/128` §6.1 |
| O-S1-LOCK | **正式库文件在 Web 服务运行期间无法被普通 `open()` 读取**（DuckDB 写连接持有 Windows 共享锁），因此 `scripts/s1-pytest.ps1` 的两个闸都是硬要求不是形式主义：8765 有监听 → `freeze S1`；`conftest.py` 的 `pytest_configure` 会对 `data/` 正式库做 sha256，服务在跑就直接 `PermissionError` → `INTERNALERROR`。**需要跑非门禁的定向 pytest 时**：用 `VD_ENV=test` + 独立 `VD_TEST_RUN_ROOT`/`VD_DUCKDB_PATH`/`VD_SQLITE_PATH` + `--basetemp <runRoot>/pytest-tmp`，并用 `VD_S1_BASELINE_FINGERPRINT=<合成的 wrapper 基线 json>`（`formal_data_root` 必须等于 `path_policy.data_root()`）跳过正式库哈希、`VD_S1_WRAPPER_OWNS_POST=<data_root>` 跳过 post 阶段。**这不等于官方 S1**：服务停掉后仍需补跑一次 wrapper | `reports/128` §6.2 脚注；`conftest.py::pytest_configure/_capture_inner_evidence`、`scripts/s1-pytest.ps1`、`scripts/s1-path-preflight.ps1` |

---

## 16. 2026-11-16 投资大师指标调研新增约束（reports/131）

| # | 硬约束/事实 | 出处 |
|---|---|---|
| I-ROCE5 | **经典比率落到 A 股前，必须先过「分母五问」**：①分母会不会 ≤0（负权益、负营运资本、留存为负）；②分子分母量纲是否一致（每股派息 ÷ 总市值 = 1e-7 这种静默失效）；③原文口径我们用的是哪种（广义「长期资产」还是狭义 PPE）；④护栏是不是拍脑袋的截断（LEAST(x,3.0) 会让 40.6% 样本顶格）；⑤早期年份样本够不够（2/54/70 只也算一个年度点）。`reports/131` 审查出 42 个大师指标里有 **13 个**犯这五类错误中的至少一类 | `reports/131` §4.1、§4.2 |
| I-NULLSEM | **「NULL 是正常的」与「NULL 是缺失」必须分野**：`goodwill`/`trading_financial_assets`/`bonds_payable`/`lease_liabilities` 的大量 NULL 是"公司本来就没有"，可 COALESCE 0；但 `total_current_assets`（金融股）、`financial_expenses`（金融股）、`report_date_close`（当时未上市）的 NULL 是结构性不适用，**COALESCE 0 会造出荒谬值**（银行 NCAVPS ≈ −全部负债/股本） | `reports/131` §3.1 各指标 traps |
| I-FINEXCL | **金融股剔除必须写进 SQL，不能只写在文字陷阱里**：本轮审查发现巴菲特「一美元测试」混入 121 只金融股、质量学派「增量 ROIC」让齐鲁银行(6.79)/江苏银行(5.90) 霸榜榜首。判据统一用 `stock_meta.sw_level1 IN ('银行','非银金融')`，**不要用 `csrc_l1='金融业'`**（同花顺/指南针/大智慧都在里面） | `reports/131` §4.2 P1-a |
| I-MCSTALE | **689009 九号公司 `indicator_ext.market_cap_at_report` 小 10 倍（已复现，2026-11-16）**：`share_capital_history` 该股全链带 `change_reason='unit_rescale:10'`，股本链被 ×10 校正过，但 `indicator_ext` 是校正前构建的，市值 = 收盘价 × 旧股本 → 恰好 1/10（2024-12-31 起 8 个报告期全是 0.1 倍；全库 43,478 观测中仅此 1 只）。连带 `book_to_market`/`tobin_q`/`ev_ebitda` 全部错 10 倍，使它被聂夫总回报率排到全市场第 1 名。**修法**：重跑 `vd data compute-extended-indicators`；**更该补的机制**：股本链变更必须触发 `indicator_ext` 重建（D28 同型） | `reports/131` §4.3 |
| I-GAPS | **数据库 5 个结构性缺口（做指标前先认）**：G1 无 GDP/宏观序列（巴菲特指标做不了，只能改名做「市值/营收」替代版）；G2 无「维持性资本支出」字段（Owner Earnings 只能用总额 capex 或折旧代理，两口径差近一倍）；G3 无信用债收益率/信用利差（格雷厄姆"2×AAA"只能用国债替代，必须改名并标注少 50–150bp 利差）；G4 无 beta/WACC/永续增长率（DCF 无法预计算，只能做参数化工具）；G5 无 gross PPE 原值（Altman Z 的 X3、Ohlson O 的部分变量只能用净值替代） | `reports/131` §5 |

---

## 17. 2026-11-16 ROCE 定稿新增约束（reports/132）

| # | 硬约束/事实 | 出处 |
|---|---|---|
| I-ROCE6 | **公式里的中文术语 ≠ 数据库列名。** 「固定资产」要区分会计科目 `balance_sheet.fixed_assets`(PPE) 与会计学意义的「全部长期资产」——两者差一个数量级：中国海油非流动资产 8,003 亿、`fixed_assets` 仅 85 亿，只取 PPE 会算出 119% 压过茅台。**取 `总资产 − 流动负债` 即取全部长期资产（会计恒等式）** | `reports/132` §1.1 |
| I-CASHX | **「剔超额现金」这类修正项在样本外会变成「制造误差项」。** 书里对印度样本的向上修正，在 A 股（现金占资产 80–90%）会把分母削到零：同花顺剔完只剩 2 亿资本、EBIT 35 亿 → **444%**；重庆啤酒分母变负；海天 90.5%、公牛 80.6%。**判据是用外部标杆校验量级**——书里标杆是 16%/22%/42%/52%，不剔现金版中位 10.3%、上限 68.4%，剔现金版上限 1,632%、45% 公司"达标"。最终**现金计入分母** | `reports/132` §1.2 |
| I-ROCE7 | **ROCE 筛选三条件（`indicator_snapshot.roce_eligible`，schema v45）**：①非金融（`sw_level1` 不含银行/非银金融——实测 121 只金融股中 100 只无 `total_current_assets`、101 只无 `financial_expenses`）；②总市值 ≥ 100 亿；③**有效 ROCE 年数 ≥ 8**（不是「上市满 N 年」：算单年 ROCE 需上一年的资本，上市满 5 年只够算出 4 个值） | `reports/132` §2 |
| I-CALIB | **派生指标必须用三个列位并列，不能只给一个中位数**：`roce_10y_median`（历史成色）+ `roce_5y_median`（趋势）+ `roce_latest`（现况）。10 年中位数会掩盖「历史好现在崩」：智飞生物 36.9%→**−66.4%**、卓胜微 44.1%→−2.6%、五粮液 31.1%→7.3%。反向的「最近才好起来」指纹是 **5 年 > 10 年**（天孚通信 18.5%→25.8%→48.4%，AI 周期） | `reports/132` §4 |
| I-GAP-CASH | **`balance_sheet` 缺「拆出资金」「其他流动资产」两列（待补）**：可筛选池 1,267 只中 **123 只（9.7%）** 的「流动资产 − 已识别经营明细」超总资产 10%（茅台 1,394 亿、汾酒 216 亿）。定稿口径下不影响 ROCE 结果（金融资产本就该留在分母），但**任何「经营性资本」衍生指标在补列前都不能做** | `reports/132` §7 |

| I-FINEFF | **金融股不能用「营运资本型」指标（不是公司不好，是指标不适用）**：119 只金融股只数占 2.1%、**市值占 21.1%**；资产负债率中位 89–93%（存款/保费是原材料）；42 只银行 **40 只缺 `total_current_assets`、41 只缺 `financial_expenses`**。硬算出来的 ROCE 是垃圾：招商银行 ROE 11.5% 但 ROCE **1.7%**（流动负债装着 80% 存款）。**量金融机构用 ROE / PB / 净息差 / 不良率 / 拨备覆盖率 / 新业务价值**，本库 `financial_sector_items` 有 33 个专用科目。排除判据用 `sw_level1`，**不要用 `csrc_l1`** | `reports/131` §11 |
| I-KLIST | **复合指标构建的 10 步检查清单**（从 ROCE 四次返工反推）：①写清指标回答/不回答什么问题 ②每一项→精确字段路径→打印 5 个样本人工核对 ③含加减先验会计恒等式 ④**用外部标杆校验量级** ⑤分母≤0 写 `status` 不设上限 ⑥查字段历史覆盖率与跨年断点 ⑦查特殊行业是否适用 ⑧派生域必须有重建触发**且**快照重发要保全 ⑨筛选用「有效数据年数」不用「上市年限」 ⑩至少三列位（历史中位/近期中位/最新值） | `reports/131` §10 |

---

## 18. 2026-11-17 返工复盘新增约束（reports/133）

这 7 条不是「规范建议」，而是**最近一个月 7 类真实返工机制**的收敛结果
（窗口内 46 commit / 23 次 fix / 60% 的修复在 96 小时内又改同一批文件）。

| # | 硬约束/事实 | 出处 |
|---|---|---|
| E-SSOT | **一个事实只能有一个实现**。任何「缺口数 / 市值 / 可信判定 / 时区 / 单位口径」在第二处再写一遍，就一定会分叉且不报错。实测：`missing_count` 三处（11,823 vs 162）、股本缺口两份 SQL（5 只 vs 26 只）、总市值三套算法（185 只差 >1%，最差 −90%）。发现第二份实现时**先合并成单一函数再改调用方** | `reports/133` §4 R1、`reports/117`/`126` |
| E-STATUS | **状态必须由事实派生，不得由「最后一个写它的人」决定**。禁止 `{**子步骤, status: ...}` 覆盖式合并；`rejected` 必须吸收（`merge_step_status`）。禁止用刷新 `calculated_at` 掩盖陈旧。证据必须带真实读数（「批量写入 N 只/M 行」而非「批量写入」） | `reports/133` §4 R2、`reports/117` P0-2、`reports/118` P1-1 |
| E-DERIVED | **派生列三件套：保全 + 重建 + 校验**。凡不由计算器 staging 产出却住在 `indicator_snapshot` 的列，必须登记 `calculator.derived_snapshot_domains()`（列名 + 重建函数），两条发布路径都走 `_derived_columns_guard()`。**只给一条发布路径打补丁 = 另一条继续清空**（2026-11-17 实测：增量路径仍在清空 ROCE 六列） | `reports/133` §4 R3、`reports/131` K5、D28 |
| E-DENOM | **每次除法过四问**：分母是什么精确字段 / 会不会 ≤0（≤0 只标 `status`，不截断不置空）/ 量级对得上外部标杆吗 / 空值是「数学不成立」还是「没抓到」。禁止用护栏（`if abs(x)>1: None`）掩盖看不懂的数字 | `reports/133` §4 R4、`docs/skills/composite-indicator/SKILL.md` |
| E-TZ | **「今天」永远是北京时间**：只用 `app.core.financial_period.cn_today()` / `cn_now()`。禁止 `date.today()`、`datetime.now(UTC).date()` 参与「距今几天 / 是否到期 / 同一交易日」。本项目已有 4 处私有 UTC+8 实现（其中一处退化成 `date.today()`），并产出过两次事故 | `reports/133` §4 R5、`reports/117` §7、`reports/118` §3 P2 |
| E-ISOLATE | **不得一票否决**：单只股票的问题只能隔离该股票（`max(50,1%)` 或占比 ≥1/3 才整批拒绝），并在响应里披露 `quarantined_codes`。熔断桶 `(adapter, data_type)`，只计「源不可用」；空适配器链是环境问题（`source_unavailable`）不是「该票没数据」 | `reports/133` §4 R6、`reports/117` P0-1/P0-4、`reports/118` P1-5 |
| E-GUARDSELF | **守卫必须自证**。新增探针/门禁/清扫逻辑时，必须同时写「它会失败」的反向用例，否则会得到 `reports/125` 那种「写了但从未生效」的守卫（哨兵精确匹配恒假 + `catch` 吞异常，空转 24 小时）。判据：一条经验没有变成脚本/测试/规则/ADR 之一，就只是文档 | `reports/133` §5、`reports/127` |

**门禁落点**（随 S1 一起跑）：`scripts/check_rework_guards.py`
（RG1 时区单源 / RG2 状态合并 / RG3 前后端单位一致 / RG4 派生域登记），
测试 `tests/regression/test_rework_guards.py`、`tests/regression/test_snapshot_derived_columns.py`。


---

---

## 19. 2026-11-18 大师指标科目复审新增约束（`reports/139`）

> 来源：把 `reports/131` 的 42 个指标逐个对到 `information_schema`（65 表 / 1,306 列）+ 4 轮只读探针。
> 这 5 条都是「不报错但会算错」型的域事实，做任何一个新指标前先看。

| # | 硬约束/事实 | 出处 |
|---|---|---|
| D53 | **`xdxr.songzhuangu` 存的是「每股送转比例」，不是「每 10 股送转 X 股」。** 用 1,056 个真实事件把 `share_capital_history` 的实际股本跳变与 `songzhuangu` 对照，分 6 档全部满足 `股本跳变 / (1 + songzhuangu) = 1.000`（按 `/10` 解释则 1.09–4.26）。因此 `app/core/indicators/extended.py:401` 的 `SUM(songzhuangu)/10.0` 是错的（实测 `bonus_share_ratio_3y` 三年累计最大只有 0.353，口径对的话 10 送 10 三年应为 3.53）；凡是「送转还原」（一美元测试的 ΔRE、Akre 腿 2 的稀释判定）都必须直接用 `1 + songzhuangu` | `reports/139` §2.4/§5.3；`.planning/2026-11-18-indicator-feasibility-audit/out/db_evidence_round2.md`（songzhuangu_unit_test）与 round3（songzhuangu_buckets） |
| D54 | **指数收盘价在 `index_valuation.extra` 的 JSON 里，不在价格表。** `price_daily_qfq`/`price_daily_raw` 只有 6 位股票代码、**0 行指数**；指数点位在 `index_valuation.extra->>'index_close'`（实测 128,074 行 / 43 个指数 / 122,695 行有值 / 2005-01-31 → 2026-11-17，由 `index_valuation_adapter.py:174/302` 写入）。任何「相对强度基准 / 市场温度计」类公式写成 `price_daily_qfq` 都是**语义空壳**（不报错、恒空） | `reports/139` §2.4；probe round2 `index_close_available` |
| D55 | **`market_cap_at_report` 的逐年覆盖率决定了「历史分位」能不能当结论**：2013 **52.7%** / 2014 **51.4%** / 2015 54.0% / 2017 59.4% / 2020 66.1% / 2022 82.1% / 2025 **96.8%**（`indicator_ext` 年报口径）。缺失不是随机的——缺失组中位总资产 5.04 亿 vs 有值组 36.62 亿（系统性漏掉小盘股）。所以**任何用市值做 10 年历史中位数/分位的指标，必须同时披露逐年覆盖率并标注「偏大盘」**；个股层面只有 689009 曾错 10 倍（已于 2026-11-17 修好，全库 `bad_rows=0`） | `reports/139` §6；probe round1 `market_cap_coverage_by_year` / `p0_9_scan` |
| D56 | **金融股判据目前有三份手写实现，且集合不一致**——`indicators/roce.py:183`（`COALESCE(sw_level1,'') NOT IN ('银行','非银金融')`）、`supplement.py:507`（`sw_level1 IN (...)`，无 COALESCE → NULL 行掉出）、`quality/null_reason_sweeper.py:752`（多一个 `'保险'` + `csrc_l1 LIKE '%金融%'` + 股票名 LIKE 兜底）。实测 `stock_meta` 里 `sw_level1` 只有 `银行`(42)/`非银金融`(79)/`NULL`(751，其中仅 52 只仍在市)，**没有 `保险` 这个 level-1 值**（保险是 `sw_level2`）。新增指标一律抄 `roce.py:183` 的写法（带 COALESCE），禁止裸 `NOT IN` | `reports/139` §2.3/§5.1；probe round1 `sector_mix`、round2 `financial_sector_counts` |
| D57 | **「空值是数学不成立还是没抓到」的落点只有 5 个 reason code**：`indicator_null_reason` 现存 129,934 行 / 69 字段；`NullReason` 枚举**已定义 6 类**（`SOURCE_EMPTY/NOT_APPLICABLE/INVALID_DENOMINATOR/NOT_DISPATCHED/MASKED_UNTRUSTED/NOT_COMPUTED`），但库里**只观察到 5 类**——`MASKED_UNTRUSTED` 要有可信门禁真正触发过才会写，属正常。新指标（尤其把「分母 ≤0」改成 `*_status` 而不是置空的那些）**必须同时把 status/reason 落库**，否则下游无法区分「这家公司数学不成立」与「这条数没采到」——这正是 R4-4 的判据 | `reports/139` §2.3/§6；probe round2 `null_reason_v2`；D37 |

| I-STRICTWIN | **多窗口中位数必须「拿满 N 年才出值」**：`MEDIAN(x) FILTER (WHERE rn <= N)` 会让只有 7 年数据的公司得到一个挂在 `roce_10y_median` 名下的 7 年中位数——名实不符。正确写法是 `CASE WHEN COUNT(x) FILTER (WHERE rn <= N) >= N THEN MEDIAN(...) END`。代价是覆盖数下降，换来「叫什么就是什么」 | `reports/133` §1.1 |
| I-ROCE8 | **ROCE 窗口与门槛（schema v46）**：窗口 5/10/20 年三档（`roce_5y_median` / `roce_10y_median` / `roce_20y_median`），每个窗口严格取满；筛选门槛 `roce_eligible` = 非金融 + 市值≥100亿 + **有效 ROCE 年数 ≥ 5**（书里「过去 5 到 10 年甚至更长时间」的下限）。20 年档需 21 份年报，只有 2006 年前上市的能进 | `reports/133` §3 |
| D58 | **`balance_sheet` 的 7 个补采科目（schema v48）的口径与恒等式**：`fixed_assets_gross`(原值)/`accumulated_depreciation`(累计折旧) 来自**新浪**（东财无这两列），其余 5 列（`other_current_assets`/`receivables_financing`/`long_term_payables`/`investment_property`/`development_expenditure`）来自**东财 by_report**。硬恒等式：**原值 − 累计折旧 − 固定资产减值准备 = `fixed_assets`（净值）**，600519 FY2025 残差 3.8e-06 元 —— 所以「用净值代原值」可以从 `approximate` 升级为 `exact` 的勾稽依据就是这个式子。三个坑：①原值/累计折旧在 **Q1/Q3 恒 NULL**（只在半年报/年报有），不许按季度用；②东财 `CURRENT_ASSET_OTHER` 与 `OTHER_CURRENT_ASSET` **不是同一科目**（实测 9 期同时非空），只能取后者、禁止 COALESCE；③银行/保险模板没有「累计折旧」列，脚本用「原值 − 净值」推导（152 行），这类行不是真值。**⚠️ 两源口径不同：禁止用「原值 − 累计折旧」反推 `balance_sheet.fixed_assets`**。全市场实测 16.07 万行里**精确闭合只有 55.0%**（88,401 行）、**库内更小 44.4%**（71,372 行）、库内更大 0.55%（888 行）、原值≤折旧 9 行 —— 说明新浪的「固定资产原值/累计折旧」覆盖范围比库内 `fixed_assets`（纯 PPE 净值）更宽。**处置**：①要原值就用 `fixed_assets_gross`、要净值就用 `fixed_assets`，两者各自独立、不得互推；②任何「用净值代原值」的公式一律标 `approximate`；③原值<净值的个别行两列置 NULL（`repair_bs_subjects_implausible.py`，只清银行 + 明显不可信的）。另：北交所老代码（43x/83x/87x，245 只 / 1.8% 行）新浪不发这 7 列，属免费源限制。**`restricted_cash`（受限货币资金）与 `inventory_provision`（存货跌价准备）补不了**——只存在于附注，东财 319 列零命中、新浪缺列，禁止走 PDF 解析（D46） | `reports/139` §11.4；`scripts/fetch_balance_sheet_subjects.py`；`.planning/2026-11-18-indicator-feasibility-audit/out/source_probe.md` |
| D59 | **`index_valuation.extra->>'index_close'` 不等于「沪深300 日线」**：122,699 行有值，但 **96% 是申万行业指数**（SW8010xx 等 31 条，**日频** 5,039 点/条）；`000300` 只有 **265 个点（月末，密度 5.1%）**。所以：①相对强度/行业对比可以用申万行业指数；②**beta 不能用 000300 日线**（只有月末点，250 日窗口只剩 ~12 个观测）；可用的替代是「全市场市值加权代理 `CAPW_MARKET`」（近 36 个月对沪深300 β=1.045 / r²=0.870）或等权 `EW_MARKET`（会把 β 系统性压到 ~0.59 倍）。`stock_beta` 表的 `benchmark`/`source`/`confidence` 三列必须如实标注用了哪一级 | `reports/139` §11.4；`scripts/compute_stock_beta.py`；`data_beta-build.md` |
| D60 | **宏观与债券曲线两个新域的口径（schema v48；AA 档 2026-11-18 补齐）**：`macro_series` —— GDP 存**亿元**（`unit='CNY_100M'`）、CPI 存百分数（`cpi_yoy` = 同比%、`cpi_mom` = 环比%、`cpi_index` = 「上年同月=100」的指数，**它不是百分数**，直接当百分比用差 100 倍）；`bond_yield_curve` —— 曲线三类来源：①`bond_china_yield` 给 **国债/商金债AAA/中短票AAA**；②**AA/AA+ 走 `bond_index_general_cbond(「市场隐含评级AA[+］信用债指数」,「平均市值法到期收益率」,「3-5年」/「1-3年」)`，2013-01-04 起 3,468 天**（写库 10,404 行，`scripts/fetch_credit_spread_aa.py`）；③国债没有同款指数接口 → 「3-5 年段」用库内国债 3Y/5Y 均值插值近似。AA(3-5Y)−国债 利差：最新 **77.46bp** / 近一年中位 69.2bp / 全历史中位 185.68bp。实测：国债 10Y 与 `treasury_yield_curve` 同日期 4,966 天 \|差\| 中位 0.0bp，商金债AAA−国债 10Y 近 1 年中位 **28.32bp**（全史 94.30bp） | `reports/139` §11.4；`scripts/fetch_macro_series.py`、`scripts/fetch_bond_yield_curve.py`；`data_macro-bond.md` |
| D61 | **分析师一致预期只能「从现在开始打点」，且源数据有重复行**：`ak.stock_profit_forecast_em` 只返回**当期快照**（无历史、不可回补），因此建 `analyst_forecast_snapshot`（主键 `snapshot_date+stock_code+fiscal_year`）并接进自动更新（每天最多 1 次，失败只 partial）。源端内部 6 页拼接重叠 → 2,802 行里 **442 只股票重复**（载荷逐字相同），去重后真实覆盖 **2,360 只 = 42.3%**（此前按行数报的 50.3% 是虚高）。**越晚开始打点，历史越短**——这是唯一一个「今晚不做就永远没有」的数据 | `reports/139` §11.4；`app/core/analyst_forecast.py`；`data_forecast-snapshot.md` |
| D62 | **当前 DuckDB schema 版本 = 48**（v47 = `roce_10y_min`/`roce_10y_cv`；v48 = `balance_sheet` 7 个补采科目 + `macro_series`/`bond_yield_curve`/`stock_beta`/`analyst_forecast_snapshot` 四表）。新增这四张表目前只有「抓取脚本」一个消费者，**按 D38 必须在下一个指标落地时接上真实消费方**（GDP→#8、CPI→#34/#41、AAA 利差→#3/#5/#35、beta→#24、一致预期→#13），否则按零引用表处理 | `reports/139` §11.4；`app/core/storage/schema.py` |
| D63 | **机构持仓域 `institution_holdings`（schema v49）**：唯一实现 `app/core/institution_holdings.py` + `scripts/fetch_institution_holdings.py`（默认 dry-run / `--yes` 单写者锁 / `--resume` / 逐期逐股隔离）。**数据源必须绕过 akshare 的 `stock_report_fund_hold`**：东财 `dataapi/zlsj/list` 返回 **22** 个字段，akshare 1.18.81 按 **23** 列名套用，导致从第 3 列起整体左移一格并丢掉 9 个字段（含 `FREESHARES_RATIO`）——「股票代码」列里出现市值就是这个原因。直接读具名字段即可，`FREESHARES_RATIO` 是**百分数**、`TOTAL_SHARES` 是**股**。口径：6 类持有人（基金/QFII/社保/券商/保险/信托）、**2005-06-30 起**、全市场 × 1 期 = 1 次请求（11 页/约 6 秒）。正式库已回补 432,523 行 / 86 期 / 5,934 只、失败 0。首个消费方 = #17 CANSLIM 的 I 项（必须过滤 `ratio_of_float IS NOT NULL`）；按 D38 已登记零引用条目 | `reports/139` §11.4；`app/core/institution_holdings.py`；`.planning/2026-11-18-indicator-feasibility-audit/out/inst_holdings_probe.md` |

| I-RANKMODE | **横截面排名不再铺扁平字段，改为条件级 `rank_mode`**（方案 C，`reports/142`）：历史上为 155 个可排名指标各铺 6 条派生字段（`{指标}_market_rank` / `_industry_percentile` / `_sw2_rank` …）= **930 条**，与 DSL 的 `rank()/rank_industry()/percentile()/zscore()` 重复实现，且把主指标淹没（ROCE 独占 21 条）。现在条件里写 `{"field":"pe_ttm","rank_mode":"sw2_rank"}`，后端 `expand_rank_modes()` 在**入口**展开成 `pe_ttm_sw2_rank` 复用既有 SQL。**旧字段名写法仍兼容**。新增派生字段前先自问：DSL 函数是不是已经能表达了？ | `reports/142` §4 |
| I-PCTUNIT | **`*_market_percentile` 存的是 0–1 小数，单位必须声明为 ratio 而不是 plain**：声明成 plain 时用户输入 90（想要前 10%）会命中 0 只且**不报错**。已实测：`>=0.9` → 399 只，`>=90` → 0 只 | `reports/142` §3 |
| I-RANKCOL | **排名口径必须三处同时可用：条件 / 排序 / 结果列**（`reports/142` §9）。只做条件会让用户"能筛不能看、能筛不能排"——筛出"行业内 PE 前 3"却无法在表格里显示它是第几。结果列用 `{"field": "pe_ttm", "rank_mode": "market_rank"}` 对象写法，由 `normalize_columns()` 归一化成 `pe_ttm_market_rank`；`run()` 与 `validate_rule_fields()` 必须同源 | `reports/142` §9 |
| I-EXPANDREC | **入口改写函数必须递归所有 dict/list 值，不能只认 `rules` 键**：`validate_rule_fields()` 的入参是 `{"conditions": {...}}`，只递归 `rules` 会让 `conditions` 里的新字段绕过展开与校验——非法值不报错、合法值只是碰巧通过，典型的「能跑不能存 / 能存不能跑」（CB-09 同型） | `reports/142` §6 |

---

## 20. 2026-11-22 股票黑名单新增约束（用户需求，无报告）

> 来源：用户要求「个股详情页一键加入黑名单，之后该股票的内容不必再出现在任何地方」。
> 落地前做了三方代码调研（前端展示面 / 后端出口 / 自动更新选股），三条裁定与四条域事实如下。

| # | 硬约束/事实 | 出处 |
|---|---|---|
| U1 | **黑名单只做读侧隐藏，绝不停止抓取**（用户 2026-11-22 裁定）。数据仍完整保留在 DuckDB、自动更新照常抓取。**不许**用 `is_listed = FALSE` 冒充黑名单：`init.py::_fetch_stock_universe()` 每天用全市场清单 UPSERT，会硬写回 `TRUE`（`update.universe_refresh_interval_days` 默认 1 天） | `app/core/blacklist.py` 模块 docstring；`app/core/init.py:286` |
| U2 | **「停止抓取」的四个硬阻碍**（所以它比「继续抓」贵得多，别再重复评估）：① 没有单一收口点，约 10 处独立 SQL 读 `stock_meta.is_listed IS TRUE`；② `auto_update_is_due()` 的判据之一是「`retry_list` 里有到期行」，停抓后历史失败行会持续拉起整轮更新并转成永久 `missing_list`；③ **readiness 是逐股阻断、不是阈值制**——停抓后市场进入新报告期，该股 `snapshot_period_alignment` 对不上即 block → `/api/ready` 503，整站受影响；④ 指数成分聚合/行业市值占比等全市场聚合会静默漂移 | `app/core/update.py:4633/1010/2096/2116/3615`、`app/core/indicators/calculator.py:535`、`app/web/main.py:213-227`、`app/core/data_quality.py:1263-1325` |
| U3 | **黑名单是用户态数据，存 SQLite 不存 DuckDB**（`stock_blacklist`，SQLite schema v20）。DuckDB 单写者+排他锁，自动更新子进程持锁时 Web 侧写会失败；`watchlist`/`screening_rules`/`manual_overrides` 同惯例。副作用：排除条件必须由 **`app/core/blacklist.py::exclusion_condition()` 唯一生成**，因为黑名单代码集合与 DuckDB 表不在同一库、无法 JOIN | `app/core/storage/schema.py`（`SQLITE_SCHEMA_V1` + v20 迁移）；`AGENTS R1` |
| U4 | **排除必须加在筛选「基础池条件」里，不能只在前端过滤**。排名/分位是跑在 `base_pool` 之上的窗口函数（`RANK()/PERCENT_RANK()/PARTITION BY csrc_l1`），池里剔掉才能让排名分母与页面可见行数自洽；只在前端 `filter` 会让百分位仍是全市场口径，且 CSV 导出在服务端生成、仍会漏出黑名单股票 | `app/core/screening/engine.py::_build_sql` / `_get_base_pool_size`（**两处条件组装必须同改**）；`engine.py` 的 `COUNT(*) OVER () AS _vd_total` |
| U5 | **单股出口的守卫只能挂一次**：`stock_detail.py` 把全部 `/{stock_code}/...`（15 个，含 PDF）挂在带 `Depends(require_visible_stock)` 的 `_guarded_router` 上，`/search` 留在 `_public_router`（它没有路径参数，走 SQL 层过滤），末尾用聚合 `router` 对外暴露单一 include 入口。**新增单股端点一律写进 `_guarded_router`**，否则结构性测试（从 OpenAPI 反向枚举全部 `{stock_code}` 路径逐个请求）会红 | `app/web/api/stock_detail.py`；`tests/regression/test_blacklist_visibility.py::test_every_stock_path_endpoint_is_behind_the_guard` |
| U6 | **黑名单股票在被屏蔽期间不删除 `watchlist` 行**，只在其上过滤显示：移出黑名单后原来自选的股票自动回来（避免"加错黑名单顺手毁掉自选"）。同理，已保存筛选结果（`screening_results.result_json` 冻结 JSON）与 CSV 导出在读取时用 `filter_rows()` 内存剔除 | `app/web/api/watchlist.py::list_watchlist`；`app/web/api/screening.py::get_saved_result` / `export_csv` |
| U7 | **「数据状态」页的重试/缺失列表按用户裁定保持照常显示**（那是运维诊断面，不是研究面）。因此 `/api/data-status/*`、`/api/readiness`、`summary` 的 `missing` 代码清单**故意不含**黑名单过滤——排查数据问题时黑名单股票必须仍然可见 | 用户 2026-11-22 裁定（详见第四问） |

| I-LABELCN | **用户可见指标名必须含中文，且后端 `display_name` 与前端 `label` 不能各说一套**（`reports/143`）：复合指标曾显示纯英文 `dividend_financing_ratio (DSL v2)`——后端 `label` 拼英文、前端 DSL 分支只读 `label`，把后端的中文 `display_name` 和前端 `FIELD_LABELS` 全绕过了。修复后优先级固定为 `display_name` → `fieldDisplayName` → label → 字段名；无中文名的复合指标统一加「复合指标」前缀。**新增字段时必须同步补中文名**，否则界面出现「资产负债表 · accumulated_depreciation」半英文。现有基础字段中文覆盖 156/156 | `reports/143` §1 |。**2026-11-16 二次复发**：把参数化字段收成基名后又漏了 4 个基名的中文名；且首版守卫测试自身有盲区（只枚举 185 个、漏 `EXTENDED_SCREENING_READY` 55 个、`STAT_FIELDS` 整段跳过）——**守卫的枚举口径必须等于实际暴露面**，否则「测试全绿但界面英文」。修法：按 `list_available_indicators` 的每个 append 站点逐一对齐，并用**变异测试**验证守卫有牙齿（删掉某条中文名必须让测试变红）
| I-COUPLING | **「同一指标 + 参数后缀」是过耦合的信号**：排名曾铺 930 个字段（155 指标 × 6），改条件级 `rank_mode` 后归零。2026-11-16 全量审计仍有 **61 个**：统计域 40 / 国债期限利差 9 / CAGR 6 / 均线 6。判据——**纯参数**（期限、年数）应收成条件参数；**需要跨值比较或有元数据审计要求**的（均线、PRD §10.7 统计域）应保留字段 | `reports/143` §2 |
| I-COMPOSE | **新需求优先用 DSL 复合指标，不要新增字段**：`app/core/dsl/` 已支持 `rank()`/`rank_industry()`/`percentile()`/`zscore()`/`normalize()`/`TTM`/`YoY`/`QoQ`/`CAGR`/rolling/lag。发布后自动出现在指标下拉且带版本与哈希锁定，筛选条件可直接引用（实测 `pe_rank = rank(pe_ttm)` 可用）。想筛「ROCE 高但 PB 低」→ 发布 `roce_5y_median / pb_mrq`，不必让后端加列 | `reports/143` §4 |

| I-PARAMCOL | **「同指标 + 参数后缀」必须收成基名 + 参数下拉，且遮蔽要向上传播**（`reports/143` §7）：`div_yield_spread_*`(9) 与 `*_cagr*`(6) 已收为 4 个入口。三条硬要求——①`expand_rank_modes()` 按**参数→排名**顺序展开（`div_yield_spread`+10y+market_rank → `div_yield_spread_10y_market_rank`）；②基名不是真实列，缺参数必须报「需要指定 xxx（可选：…）」而不是「未知字段」；③**遮蔽必须传播**——具体列被判 `masked_untrusted` 时基名也要进 `unavailable`，否则用户能选中一个注定 409 的入口 | `reports/143` §7.1–§7.2 |
| I-GRIDAUTO | **CSS Grid 自动放置 + v-if 控件 = 轨道错位事故**（`reports/143` §8.1）：条件行有 6 条轨道但子元素数量随 v-if 变化，参数下拉缺省时「排名口径」掉进 88px 轨（文本区 27px，只显示 1 字 + 省略号），第 7 个元素还会掉进 40px 序号轨。**修法**：轨道数按最大子元素数定，每个控件显式 `grid-column`，小屏断点里再解除。**另**：naive-ui `n-select` 的 `consistentMenuWidth` 默认 `true`，弹层宽度锁死为触发器宽度——窄下拉必须加 `:consistent-menu-width="false"`，否则「点开也看不全」 | `reports/143` §8.1 |
| I-SORTUI | **排序不属于筛选规则，放在结果页点表头**（`reports/143` §10，2026-11-16 用户裁定）：筛选侧已删「结果排序」区块。曾经排序写在 `rule_json` 里有三个看不见的副作用——①改排序 = 新建规则版本；②服务端 `ORDER BY` 在 `LIMIT 5000` **之前**，换排序会改变「留下哪 5000 家」；③严格模式下排序字段会被并进 strict 断言、可能过滤掉行。**筛选只负责选公司，排序只负责显示**。结果页每列 `sorter: 'default'` 为纯前端排序；导出走服务端顺序，界面已加提示 | `reports/143` §10 |
| I-SORTVER（历史） | 排序曾混进规则版本（PRD §12.5/:764 把排序定位在结果页，属实现漂移）；已于 2026-11-16 按用户裁定改为结果页表头排序，详见 I-SORTUI

## 21. 2026-11-22 多会话同仓并发：机器级环境事实（`reports/144`）

> 来源：两个 AI 会话在**同一个工作树、同一个分支**上并行开工，一次踩出 6 类冲突
> （`reports/144` §2）。规则本体在 `AGENTS W4`/`W8`，命令清单在
> `docs/skills/multi-agent-safe-session/SKILL.md`。这里只登记**硬事实**——
> 哪些东西 worktree 隔不开、哪个判据是硬编码的，免得后人当 bug 改掉。

| # | 硬约束/事实 | 出处 |
|---|---|---|
| E8 | **`git worktree` 只隔离「文件 + 分支」，隔不开「端口 / Python 进程表 / 正式库」。** 端口与进程表是机器级的；`data/` 是 gitignore 的，**worktree 里根本没有**（只读正式库要走绝对路径，跑回归走 `s1-pytest.ps1` 的临时库不受影响）。因此：①一个 worktree 一个 `web.port`，绝不两个会话抢 8765；②**全量 S1 天然机器级串行**，只能由主控跑一次 | `reports/144` §3 表；`config/default.yaml:6` |
| E9 | **S1 包装器的 preflight 是机器级判据，会被「别人的进程」拖红**，三种报错各有出处：`Python process state changed during formal capture`（`scripts/s1-path-preflight.ps1:329`，采样窗口内 Python 进程集合变了）、`Value Dashboard service is listening on 8765 - freeze S1`（同文件 `:362`）、`Process(es) survived into After capture`（存活进程不一定是本会话派生的）。**看到这三条先查是不是别人在跑，不要绕过** | `reports/144` §2 C3/C4；`AGENTS W6` |
| E10 | **`s1-path-preflight.ps1:362` 的 8765 是硬编码，而 `web.port` 可配——这是故意的**。改成读配置会让「别人把服务起在 8766 读正式库」漏网。宁可误拦不可漏拦；同一段还有正式 DuckDB 写锁检查作第二道腿 | `reports/144` §6 T3（**不动**） |
| E11 | **`.planning/` 是 gitignore 的**：任何写在里面的会话产物、租约、计划，**新克隆看不到、另一台机器看不到**。所以「文件租约」若要跨机生效，不能只落 `.planning/`（这也是 `reports/144` §6 T1 未做的原因之一）；反过来，会话结论必须回写 `docs/` | `AGENTS` 工作区边界；`.gitignore` |
| E12 | **提交边界要自洽**：`73bb498..3726e5f` 连续 5 个提交里 `app/web/api/screening.py` 都 `import app.core.blacklist`，而该模块到 `79f15e4` 才入库 → 这 5 个提交 `git archive` 出来直接 `ModuleNotFoundError`（HEAD 自洽，只影响 `git bisect`/考古）。**新建模块必须先进库，再让别人 import** | `reports/140` §14.5；`reports/144` §2 C2 |
| C10 | **多会话开工自检有执行器了**：`uv run --locked python scripts/session_preflight.py`（`AGENTS W4` 的执行器，退出码 2 = BLOCK）。查 4 项：脏工作区 / 额外 worktree / 别人的 pytest / 8765 被占。**fail-open**：探测本身失败只降级 WARN，不锁死 | `scripts/session_preflight.py`；`tests/regression/test_session_preflight.py` |
| C11 | **编码事故有门禁了（RG10）**：仓库内 `.py/.md/.vue/.ts/.yaml/.json/…` 不得含 `U+FFFD` 替换字符。零误报——它不是任何人会故意敲进源码的字符；**要演示乱码请用文字 `U+FFFD` 描述，别留字面字符**（本文件与 `reports/144` 都踩过这个自伤）。扫描跳过 `.venv`/`node_modules`/`dist` 等 | `scripts/repo_integrity_guards.py::check_no_replacement_char`；`AGENTS W1` |

| I-DATE0101 | **CSMAR 一个批次把「上年年报」写成「次年 01-01」，全库 44.9 万行**（`reports/146`）：8 张表（`csmar_balance_items` 71,858 / `report_metadata` 71,860 / `csmar_income_items` 71,525 / `cash_flow_activity` 62,370 / `cash_flow_indirect` 62,369 / `csmar_cashflow_items` 62,367 / `csmar_financial_items` 45,725 / `financial_sector_items` 1,014），全部同一批次 `8c165b0a…`（2026-09-18）。**证明方向**：与上一财年 12-31 三列全同 81.0%，与同年 12-31 全同 **0**。危害：`ORDER BY report_date` 的「最近一期」把 `2024-01-01` 当新年度期次、LAG/TTM 多伪期次、覆盖率重复计数（`cash_flow_indirect` 有 25.5% 是这类行）。**修法**：`app/core/report_periods.py` 单一实现 + `scripts/repair_nonstandard_report_dates.py`（默认 dry-run，`--apply --confirm-write` 才写，改期后强制重算 `report_type`）；写库守卫 `SupplementFetcher._drop_nonstandard_periods()`。全库 dry-run：可删重复 418,455 + 可改期 30,633 | `reports/146` §1 |
| I-QTRDEP | **季报 EBITDA 是「源确实没有」，而且小分母百分比会骗人**（`reports/146` §3）：曾有 agent 用「CSMAR 03-31 覆盖率 98.09%」推翻「季报不披露补充资料」，复核发现分母只有 **33 行**（2023-03-31 全库 33 行 / 上市 5,580 家 = 0.6%），CSMAR 的 03-31 合计 5,823 行覆盖 24 年、平均每期 **242.6 只**。**结论**：A 股一季报/三季报绝大多数不披露现金流量表补充资料 → 折旧摊销拿不到 → EBITDA 算不出来，**修不了**；处理方式是回溯到最近可算期（半年报/年报）并在界面标「2026 半年报口径」。**教训：看到覆盖率百分比先问分母** | `reports/146` §3 |
| I-ELIGNULL | **`roce_eligible` 留 NULL = 双向漏筛**（`reports/146` §5）：`SNAPSHOT_UPDATE_SQL` 聚合左表曾是 `roce_history`，无 ROCE 历史的股票（新股/金融股）在 agg 里没有行 → `UPDATE ... FROM` 碰不到 → 停在 NULL。`WHERE roce_eligible` 与 `WHERE NOT roce_eligible` **都不命中**，用户按「非金融·市值≥100亿·有效年数≥5」筛会静默漏公司（正式库曾 115 行）。修法：左表改 `indicator_snapshot` + `COALESCE(n5,0)`。**任何"布尔筛选标志"都不许留 NULL** | `reports/146` §5 |

| I-LEASE | **正式库写入必须持跨会话租约**（`reports/147`）：`scripts/session_lease.py`（O_EXCL 原子抢占 + PID 存活优先/年龄兜底 + TTL 1800s 续租 + 排队登记）、`scripts/run_db_maintenance.py`（抢锁→逐步执行→每步续租→finally 释放）、`session_preflight.py` 第 5 项检查（别人持有 → **BLOCK**）。租约在 `<data>/.locks/db-write.lease.json`。抢不到就 `enqueue`，禁止忙等/强拆 | `reports/147` §2–§3 |
| I-WTPL | **链接工作树可以共用正式库**（`reports/147` §4）：`path_policy` 额外接受 `shared_data_roots()`（`git rev-parse --git-common-dir` 的父目录/data），否则 worktree 会话永远无法跑维护脚本。**踩坑**：`subprocess.run(text=True)` 在 Windows 按 cp936 解码，中文路径变 mojibake → 必须显式 `encoding="utf-8"` | `reports/147` §4 |
| I-PARTIAL | **部分期次补采会删掉其他期次**（`reports/147` §6，我造成的真实事故）：`delete_scope='all'` 旧实现只按 `stock_code` 匹配 → 补 `2025-06-30` 一期时把 5,575 行 2025 年报 + 5,579 行 2026 半年报一起删了。修法：删除范围加 `t.report_date IN (SELECT DISTINCT report_date FROM _supp_rows)`。**补采前后必须核对各期行数**；`csmar_*_items` 是冷归档 parquet **视图**（不可删、也不该删） | `reports/147` §5–§6 |
| I-PRELIST | **「早于上市日的报表」是误报，一行都不能删**（`reports/146` §11）：5,387 只的上市前数据**紧邻上市日**（招股书口径）、断档 >3 年的 **0 只** → 不存在主体错配。434 只「上市前 ≥10 年数据」是**未上市股份公司同样报送年报**（厦门银行/上海银行/中金公司），`001267 汇绿生态` 是**重新上市**。按「早于上市日就删」处理会误删 61,405 行真实历史。**注意**：`stock_meta.listing_date` 是「本次上市」日期，不是「公司有多久财报」；按用户口径「上市时间 ≤5 年先筛掉」用它是对的，但别拿它当数据长度指标 | `reports/146` §11 |

| I-MERGED | **修复必须合进用户运行的那条分支，否则等于没修**（`reports/148` §1）：工作树里改完就报"已修复"是错的——用户看的是主检出。判定方法：在**主检出**里 grep 修复特征串（如 `_EXTENDED_COVERAGE_LOOKBACK`），命中才算真的生效；再直接调一次 `list_available_indicators` 复核数字 | `reports/148` §1 |
| I-NASELECT | **naive-ui `n-select` 的兜底选项会绕过中文解析**（`reports/148` §2）：value 不在 options 里时 `Select.mjs` 的 `wrappedFallbackOptionRef` 会合成 `label = String(value)`，而 `render-label` 拿到的就是这个兜底 label —— 于是历史字段名原样显示英文（截图 `roce_10y_median_i…`）。**修法**：给下拉加 `:fallback-option="v => ({label: fieldDisplayName(String(v), String(v)), value: v})"`。另：数据侧要在载入规则/草稿时把 `<base>_<mode>` 迁移成 `{field: base, rank_mode: mode}`，`POST /draft` 不校验字段是脏名的长期温床 | `reports/148` §2 |
| I-UNAVLIST | **「不可用」列表不能混入"改名"字段**（`reports/148` §1.3）：`dividend_yield → ttm_dividend_yield` 是同一指标换列名，算进「当前报告期不可用指标」会让这个列表**永远清不空**且语义错误。前端按 `reason==='deprecated'` 拆出单独提示行 | `reports/148` §1.3 |
| I-RE2ZS | **DuckDB 的 RE2 `\s` 不覆盖全角空格与 NBSP**（2026-11-23 实测）：`regexp_replace(name,'\s+','','g')` 对 `五　粮　液`（U+3000）和 NBSP **不生效**，必须用 **`[\s\p{Zs}]+`**；而 `'\u3000'` / `'\x{3000}'` 写法在 RE2 里直接 `InvalidInputException: invalid escape sequence`。四种空白（单空格/双空格/U+3000/NBSP/混合 tab）逐条实测过 | 本会话 p1-search |
| I-NAMESPACE | **`stock_meta.name` 内嵌空格**（数据源原样带过来）：全表 265 行带空格、**上市（搜索可见面）36 行**，真值形如 `'五 粮 液'`、`'万  科Ａ'`。直接 `name LIKE '%五粮液%'` **永远匹配不上** —— 用户报的"五粮液搜不到"就是这个。修法：**查询侧**归一（不改库数据）。另：`pinyin` 是从原始 name 生成的、**同一缺陷原样继承**（`'wu liang ye'`），裸 `OR pinyin LIKE` 会原样复现该 bug | 本会话 p1-search |
| I-SQLNOW | **`tests/support/seed.py::sql_now()` 是 SQLite 语法**：它生成 `datetime('now','±N unit')`，而 **DuckDB 没有 `datetime()` 函数**（`CatalogException: Scalar Function datetime does not exist`）；DuckDB 侧只能表达裸 `CURRENT_TIMESTAMP` / `CURRENT_DATE`，任何 `CURRENT_* ± INTERVAL` 都**不可收敛进工厂**。这是"看着能用、跑起来炸"的陷阱 —— 判"可收敛"之前必须**真跑一次** | 本会话 p6-seed-audit |
| I-STRIXEMPT | **严格可信模式的字段级 strict 血缘只覆盖极少数字段**：实测 114 个可筛选字段里**只有 2 个**有 strict 血缘 → 对**计算/派生字段**（`roce_10y_median` 0 条血缘、`total_market_cap` 33.8 万条全是 `derived_calculator`/approximate）要求抓取血缘是**范畴错误**，会让严格模式下 112 个字段**永久空集**。修法（fail-closed）：**注册表豁免**（`derived_snapshot_domains()` + `EXTENDED_COLUMNS` + `DERIVED_FIELDS`）+ **生产者证据**（全部来自 `derived_calculator`）+ **输入下沉**（SQL 派生字段的输入列仍逐个校验）；**零审计记录 ≠ 派生**，否则删血缘就能绕过 strict | 本会话 p4-strict-screen |
| I-SORTSTR | **naive-ui `sorter:'default'` 会按字典序排数值**：它两边都是 string 时走 `localeCompare`，而历史筛选结果行是 `json.dumps(default=str)` 存的 → `total_market_cap` 变成 `"1.2e+11"`，**按市值排序是错的**；number 与 string 混比还直接 `return 0`（**点了没反应**）。修法：显式数值比较器 + `@update:sorter` 跟踪方向（naive-ui 是"比较结果 × 方向系数"），空值恒排末尾 | 本会话 p3-rankmode |

## 22. 2026-11-20 个股研究的数据引用口径（`reports/153`）

> 背景：宇通客车（600066）研究中，AI 把库字段直接喂进定价模型，被用户当场抓出 3 处口径问题。全部属于"数字没错、引用方式错"，比算错数更危险。

| # | 约束 | 依据 |
|---|---|---|
| D53 | **`ttm_dividend_yield` 是严格 TTM，不是年度口径**：实现为「价格日前 12 个月内已除息的分红合计 ÷ 当日收盘」（`calculator.py::_calc_dividend_yield_and_spreads` L1560-1600）。它会**把落在窗口外的中期分红挤掉**——宇通 2025-09-11 的 0.5 元中期分红，在 2026-11-19 价格日下已出窗，于是 TTM = 2.0 元 → **6.31%**；而同花顺等厂商用**年度口径** 2.5 元 → **7.62%**，差 1.31pct。**报告里出现股息率必须同时给两个口径并声明用于决策的是哪个**；拿 TTM 值套「股息率 + g」这类需要"年度分配能力"的模型属口径失配 | `reports/153` §1.2 |
| D54 | **分红描述必须区分「年度对应」与「实际付现」**：宇通 2025 年度分红 55.35 亿 ÷ 2025 年 OCF 32.0 亿 = **0.58**（赚的够不够分）；但 2025 自然年实际除息 33.21 亿 ÷ 32.0 亿 = **1.04**（当年没动存量）；动用存量的是 **2026-05-15 那笔 44.28 亿**（÷ 32.0 = 1.38）。**把「年度对应口径」说成「当年靠存量垫」= 归错年份** | `reports/153` §1.4 |
| I-PRICEASOF | **报告里的"现价"必须与结论同一天，且落在最新交易日**：宇通 v1 用 2026-11-19 的 31.71 写"现价"，而结算日是 11-20（收 32.81），导致 PE 12.89 vs 13.34、PB 4.91 vs 5.09 全线偏低 3.5%。**凡基于价格的结论，先 `select max(trade_date)` 再取价**，并把日期写进正文 | `reports/153` §1.1 |
| I-2NDSRC | **公司行为（分红/投资/回购）必须追到公告原文，不得引用投资者提问或二手转述**：v1 里"1 亿美元基金"来自互动平台投资者提问，虽然后来证实真实（临 2026-045，Lochpine Green Fund I, LP，占 2025 年末总资产 2.2%），但当时未核验就写成了"信号转向"。**先找公告编号，再下定性结论** | `reports/153` §1.5 |
| I-RATEREAD | **读 `indicator_snapshot` 的利差列时必须逐列核对，别按顺序猜**：`div_yield_spread_10y = 4.7317` 反推 10Y = 1.5753%，与 `treasury_yield_curve` 一致；本次误读成 1.18%（那实际是 **1 年期** 1.173%）。**用 `select *` 打印列名，不要靠位置数** | `reports/153` §1.6 |


## 23. 2026-11-22 「好公司」反面推导的四条规则（李大霄）

> 用户提问：他除了「黑五类」，还讲「做好人、买好股、得好报」和一整套好公司标准，
> **能不能从好公司的反面反推坏公司特征？** 能，且这批比「黑五类」更适合做黑名单——
> 「黑五类」量的是**估值贵不贵**（会均值回归），「好公司」标准量的是**公司本身好不好**
> （更接近身份型）。已落成 4 条预置规则（`goodcompany.*`），与黑五类 5 条合计 **9 条**。

**他的好公司口径（按时间，全部有出处）**

| 时间/出处 | 说了什么 |
|---|---|
| 2012-08-25 证券时报网《优质公司有四标准》 | ①领导人是正直好人不是骗子；②为社会持续创造财富而非毁灭财富；③善待股东/员工/社区/自然；④被抛弃时价格远低于价值 |
| 2017-01 华夏时报 | 「九个字：做好人、买好股、得好报」；投资是优秀品质的大比赛 |
| 2018-01-29 界面（**他本人署名**）《如何从全球投资者角度审视蓝筹股》 | 8 个角度（规模/行业地位/成长性/全球扩张…）；**最优质 = 分红稳定、现金流扎实、资产负债表干净** |
| 2024-07 上海证券报退休访谈 | 「上市公司要**真实**，真实而不造假的上市公司才是保护散户最重要的基础」 |
| 2024-09 / 2026-01 微博财经之夜 | **好公司五个维度：对客户→对员工→对股东→对社会→对自然，顺序重要，第三才是对股东**；「掏钱 vs 塞钱」：掏钱=减持+没完没了增发融资，塞钱=持续现金分红+回购注销 |

| # | 硬约束/事实 | 出处 |
|---|---|---|
| U16 | **反推的落点只有 4 条能量化，其余是数据缺口**（诚实划界）：对股东（分红/融资）✅、资产负债表干净 ✅、现金流扎实 ✅、不造假（代理）✅；**对客户/对员工/对社会/对自然 ❌（无客服、员工流动、环保处罚、社区数据）**、**领导人是否正直 ❌（无诚信/处罚表）**、**大股东减持 ❌（无减持事件域）**、**回购注销 ⚠️（有 `buyback_events` 表但未进 `indicator_snapshot`，规则引用不到）** | `app/core/floating_blacklist.py::GOOD_COMPANY_INVERSE_RULES` 上方注释 |
| U17 | **`revenue_yoy_fy` 不在筛选白名单**（只是 `indicator_snapshot` 的物理列，`SNAPSHOT_COLUMNS` 里没有）。首版「伪成长股」误用它，规则一执行就 `ValueError: 未知筛选字段`——而当时 29 个测试全绿，因为**没有任何用例真正执行过预置规则**。现改 `revenue_yoy`(TTM 同比)，并补两道守卫：①静态——每条预置规则引用的字段必须落在 `SNAPSHOT_COLUMNS ∪ EXTENDED_COLUMNS ∪ NORMALIZED_FIELDS ∪ METADATA_COLUMNS ∪ STATEMENT_FIELDS` 里；②实跑——9 条规则逐条 `evaluate_rule()`。两条都验证过「注入坏字段会红」 | `tests/regression/test_floating_blacklist_rules.py::test_every_preset_rule_field_is_selectable` / `test_every_preset_rule_actually_executes` |
| U18 | **「上市满 N 年才评判」是相对年限，靠 `pool.min_listing_years`**（与 `max_listing_years` 对称）。「掏钱型」与「长期不分红」都设 `min_listing_years=5`：上市不满 5 年融资一次是正常发育，不能算"掏钱"；5 年 ≈ 一个完整融资-回报周期。**绝不写「2015 年之后上市」这类绝对口径**（回扣 U9） | 同上；`ScreeningEngine.run(min_listing_years=…)` |
| U19 | **小盘股规则按用户裁定改为默认开启**（原话「小盘股我是不会碰的」）。但 note 里必须保留风险提示：小盘是**风格因子不是质量问题**，2013–2015 创业板牛市、2019–2021 中小盘都打过这条的脸。改默认值时**不要**顺手删掉这条提示 | `PRESET_BY_KEY["lidaxiao.small_cap"].enabled_by_default`；`test_small_cap_is_enabled_per_user_ruling` |
| U20 | **「资产不干净」用 OR 不用 AND**：高商誉（`goodwill_ratio≥20%`）与高杠杆且利息还不动（`debt_ratio≥80%` ∧ `interest_coverage<2`）是**两种不同的病**，要求同时成立会漏掉绝大多数真实风险。已知误杀：银行/保险/地产 `debt_ratio` 天然 90% 上下，会被大面积命中 | `goodcompany.dirty_balance_sheet` |
| U21 | **「纸面利润」是造假的代理信号，不是造假证据**：`cf_to_net_profit<0.5` ∧ 净利润>0 ∧ 净利润同比>0 只说明「利润在涨、账上没钱」，要定性得再去 `indicator_ext` 看应收/存货周转。已知误杀：垫资扩张期公司、银行保险（现金流定义不同） | `goodcompany.paper_profit` |
| U23 | **「掏钱型」按上市年限分两档**（用户 2026-11-22 裁定）：上市 **5–10 年**要求分红融资比 **≥50%**；上市 **10 年以上**要求 **≥100%**（「从股东那里拿的东西要少于你送给股东的」）；**上市不满 5 年不评判**（时间太短）。实现方式是两条互不重叠的规则 `goodcompany.cash_sink_5_10`（min=5,max=10）/ `goodcompany.cash_sink_10plus`（min=10），因为一条规则只能有一套条件。想让「不满 5 年一律回避」，改「次新股」的 `max_listing_years` 1→5 即可，不必新增规则 | `app/core/floating_blacklist.py`；`test_cash_sink_is_split_by_listing_age` |
| U24 | **分红口径 = 总量，不看连续性**（用户 2026-11-22 最终裁定，推翻了本文件先前两版：「分红年份覆盖率」与「最近连续分红 N 年」**都作废**）。用户原话：「连续多少年分红什么都说明不了，分的钱很少也不好说吧。我只关注总体，不太看重细节，只要它是愿意给股东钱的就行。」→ 规则 `goodcompany.no_cash_back` **已退役**（登记在 `RETIRED_PRESET_KEYS`，启动时连同其浮动成员一并从已装库清掉——因为 `ensure_preset_rules()` 只插不删，光从代码里删对已装库不生效）。总量口径由「掏钱型」两档全权覆盖 | `app/core/floating_blacklist.py`；`test_dividend_continuity_rule_is_retired` / `test_retired_preset_is_purged_from_existing_database` |
| U26 | **「次新股」门槛 = 上市不满 5 年**（用户 2026-11-22 裁定：**「1 年还是太短了，我不希望买这么新的股票」**）。李大霄原话换算出来是 1 年（2013-12-31 距 2014-12 首次提出 342 天 ≈ 0.94 年），**规则里写 5 年**——1 年是「次新属性消失」的市场共识节点，5 年才够看清一轮完整经营与分红记录（与「掏钱型」门槛对齐）。两者不矛盾：1 年来自他的口径，5 年来自用户的风险偏好。实现仍是 `pool.max_listing_years=5` 的**相对年限**，绝不写绝对日期 | `lidaxiao.newly_listed`；`test_newly_listed_is_five_years_per_user_ruling` |
| U27 | **分红融资比 100% 是「性质分界线」，不是可调的阈值**（用户 2026-11-22 强调：「分红融资比必须大于100%。大于100%的意义是：它给股东的，比它从股东手里拿的还多。这个意义远大于 99%，就像你能达到 100 分的意义，并不是你比 99 分多了 1 分。」）。所以：**上市 10 年以上要求 `> 100%` 严格成立**（条件写成 `ratio <= 100` 即拉黑，正好 100% = 给的和拿的相等，不等于「给得更多」，同样不合格）；**上市 5–10 年容忍到 50%**（用户：「10 年以内达不到100%，我可以理解；10 年以上都分不到100%，这个我是不可以原谅的」）。**任何情况下不得把 100% 下调成 80% 之类的"务实值"** | `goodcompany.cash_sink_10plus`；`test_ten_year_cash_sink_requires_strictly_above_100_percent` |
| U28 | **黑名单规模不是问题，漏掉雷才是**（用户 2026-11-22 定调，推翻本仓库此前的「规则太多」顾虑）。用户的论证：①能投资的公司是少数，满足二八甚至九一定律；②筛掉八九十只里即使有一两只十倍股，「错过了就错过了」；③但放宽会多放进 10–20 个雷，而**本金损失不可逆**；④剩下那 10–20 只好股票里同样有十倍股，只需要抓住抓得住的；⑤小市值/过去业绩差的公司增长空间高，但「全部加起来能不能打过茅台这一只」——不对称收益结构决定了应该严格筛。**因此：不要以「黑名单太大」为由建议放宽任何阈值**；评估规则时唯一的判据是「它是否挡住了会永久损失本金的公司」 | 用户口述裁定（无报告）；`docs/skills` 无 |
| U29 | **「借贷分红」按证监会《上市公司监管指引第 3 号》原文三要素量化**（2026-11-22 新增规则）。监管原文：「对**资产负债率较高且经营活动现金流量不佳、存在大比例现金分红情形**的公司保持重点关注，防止对企业生产经营、偿债能力产生不利影响。」→ 三个条件一一对应：① `debt_ratio >= 0.60`（**监管未给数字，60% 是本仓库判断值**）；② `cf_to_net_profit < 1`（现金流没利润多 = 不佳）；③ `payout_ratio >= 0.80`（**80% 有官方出处**：沪深交易所对拟上市企业「大额分红」红线＝三年累计分红/净利润 > 80%）。外加 `income.net_profit > 0` 保证分母为正。**更严写法**：③→`>=1` 且 ②→`<=1` 时数学上严格蕴含「分红 > 经营现金流」。注意本规则**未排金融股**（银行分红该用资本充足率单独看）；要排在最前加 `is_financial = 0` | `goodcompany.debt_funded_dividend`；`test_debt_funded_dividend_mirrors_regulatory_three_elements` |
| U25 | **`is_financial` 是筛选层可用的 0/1 布尔列**（`1`=金融股：银行+非银金融+csrc 兜底），由 `base_pool` 里调用 `sector.is_financial_sql("m")` 生成，**不在 DSL 里手写第二份行业判据**（AGENTS R1）。杠杆类规则必须先过 `is_financial = 0`：银行的「负债」是存款、保险的是准备金，那是原材料不是杠杆，用同一把尺子会把整个行业先天判死刑（用户 2026-11-22 要求）。新增：`METADATA_COLUMNS['is_financial']` + `screening-format.ts` 中文名（`test_indicator_label_coverage` 会拦） | `app/core/screening/engine.py`；`test_balance_sheet_rule_excludes_financials` / `test_is_financial_field_comes_from_sector_module` |
| TODO-LATESTDIV | **✅ 已作废（2026-11-22）**：原待办是「新增 `latest_div_year` 让『最近连续分红』能保证最近一年也分了」。但用户随后裁定**分红连续性整个不看**，只保留总量口径（分红融资比），所以这个字段不需要了。留此条目只为防止有人翻到旧讨论又去做一遍 | `reports` 无；用户口述裁定 |
| U22 | **「小盘股」按市值划，不按股数划**（用户 2026-11-22 质疑后改）。李大霄原话确实是股数（2016-12-08 证券之星：「流通股本小于 5 亿股，且自由流通股本小于 1 亿股」），但这套判据有缺陷：**股数 ≠ 估值**（1 亿股 × 1 元 = 1 亿市值，1 亿股 × 100 元 = 100 亿市值），而他的论点是「小盘股比大盘股**贵**」；更关键的是**股数门槛本身也是绝对口径**——2015 年「5 亿股」≈75 亿市值，今天同名门槛对应的市值完全不同，与「2013-12-31 之后上市」同型，都会随时间漂移。现规则 = `total_market_cap` 的**全市场百分位 ≤ 0.30**（相对口径，永不失效）。门禁：`test_small_cap_uses_market_value_not_share_count` 断言条件里不得出现 `circ_shares`/`total_shares` | `app/core/floating_blacklist.py` PRESET_RULES 第 1 条；`tests/regression/test_floating_blacklist_rules.py` |

---

## 22. 2026-11-22 浮动黑名单（规则库）：语义与口径裁决

> 用户裁定：维护一个大的规则库，讨厌的规则都加进去；对整个库筛选，符合的全部拉进
> **浮动黑名单**；每次更新比较，**有进有出**。彻底拉黑不参与比较；浮动拉黑由规则直接完成，
> **前端不提供任何手工入口**——想让某只股票浮动拉黑，去改规则。
> 实现：`app/core/floating_blacklist.py` + SQLite schema **v23** + 自动更新最后一步。

| # | 硬约束/事实 | 出处 |
|---|---|---|
| U8 | **两套黑名单的分工不容混淆**：`stock_blacklist`（彻底）= 人手工点详情页、身份型事实（造假/退市/审计非标）或"我就是不想看"，**只由人增删**；`blacklist_rules` → `blacklist_floating`（浮动）= 规则算出来的特征型判断，每轮重算。读侧排除的唯一入口是 `blacklist.excluded_codes()`（并集），求值路径必须用 `blacklisted_codes()`（只含彻底） | `app/core/blacklist.py`；`app/core/floating_blacklist.py` |
| U9 | **规则里禁止绝对日期/裸年份**（用户明确要求）。原始口径来自李大霄「黑五类」，他 2015-07-27 那版把两条写成绝对时间：「次新股 = 上市日期在 **2013-12-31** 之后」「伪成长 = **2011**>30%、**2012**<20%、**2013**<10%」——这两条 2016 年就再也匹配不到东西。换算准则：**把绝对时点折算成「距他说话那一刻还有多久」，落成相对年限/相对形态**。具体：2013-12-31 距 2014-12-08（首次提出）342 天 ≈ **0.94 年**、距 2015-07-27 573 天 ≈ 1.57 年 → 取整 **1 年**（`pool.max_listing_years=1`）；三年逐级下滑 → **CAGR3 ≥ 20% 且 最新年报同比 ≤ 10%**（成长断崖）。门禁：`test_floating_blacklist_rules.py` 扫**可执行部分**（conditions/pool）不得含 `YYYY-MM-DD` 与 `(19\|20)xx`；`note` 里保留日期是故意的（那是推导说明） | `reports` 无（用户口述裁定）；`app/core/floating_blacklist.py::PRESET_RULES`；`tests/regression/test_floating_blacklist_rules.py` |
| U10 | **「题材股」只能是代理口径，且我们库里没有概念/题材标签表**（已核：`indicator_snapshot` 无概念列、无题材域）。李大霄本人也没定义"哪些股票算题材"，只给了"题材概念股中总市值<50亿"。代理 = **故事溢价 + 投机度 + 他给的市值门槛**：`total_market_cap<50亿` ∧ `turnover_rate≥5%`(20日均换手) ∧ `pb_mrq≥3` ∧ `roe<5%`。**已知误杀**：真成长股放量初期会命中。**默认关闭**。不要改用公告热词表——那会过期，等于再造一张每年要维护的关键词表 | `app/core/floating_blacklist.py` PRESET_RULES 第 5 条 |
| U11 | **浮动黑名单求值时，基础池只能剔「彻底拉黑」，绝不能剔浮动成员**。否则上一轮已浮动的股票会被规则自己筛掉 → 每轮全部"退出"→ 名单在进/出之间反复抖动。实现开关 `ScreeningEngine.run(pool_excludes_floating=False)`，且**两条分支（批量化 `_BatchedSqlite` 与单开连接）必须同口径**——第一版只接了其中一条，反向用例当场抓出（AGENTS R3 同型坑） | `app/core/screening/engine.py::run`；`test_second_run_does_not_self_exclude`（注入 bug 会红：`assert 2 == 0`） |
| U12 | **规则命中数超上限 = 不更新该规则名册，而不是静默少拉黑**。`MAX_RULE_MATCHES=5000`（与引擎 `MAX_RESULT_ROWS` 对齐）；`result["truncated"]` 为真即抛 `RuleTooBroadError`，该规则本轮标 `error` 并保留上一轮名册。理由：截断方向是"少隐藏"，属静默漏放 | `app/core/floating_blacklist.py::evaluate_rule` |
| U13 | **规则求值失败不许清空名册**：单条规则抛错时保留它上一轮的名册（report 里记 `kept_previous`），整步异常时本步骤 failed、库里原样不动。一次坏规则不该让用户已接受的浮动黑名单全部赦免 | `floating_blacklist.refresh`；`test_broken_rule_keeps_previous_roster` |
| U14 | **默认开关是裁决，不是随手**：次新/绩差/伪成长 **默认启用**；小盘股 **默认关闭**（风格因子不是质量问题，2013–2015 创业板牛市、2019–2021 中小盘都打过脸）；题材股 **默认关闭**（proxy 误杀最高）。预置规则**幂等灌入且不覆盖用户改动**（`rule_key` 唯一 + 只插缺的） | `PRESET_RULES.enabled_by_default`；`test_seeding_does_not_overwrite_user_edits` |
| U15 | **浮动黑名单的 TTL 是「规则里只用滚动/当期指标」的副产品，不是独立机制**。换手率是 20 日滚动、PB/ROE 每期重算 → 热度退了、业绩好了，下一轮自然不命中 → 自动出名单。**一旦有人在规则里写绝对日期，TTL 就消失了**（回扣 U9） | `docs/skills/...`；U9 门禁 |

---

*变更记录：2026-09-01 创建（从 reports/61/75/77/81/84/86/92/96/97/98/99/100/101/102、STATUS、config、代码核验聚合）。2026-09-01 体检修复：T3 关闭、E6 补充直连回退。2026-09-02 技术债补全：T1 评估、T2 冷归档恢复 CLI、T4 隔离分红审计 CLI、T5 东财单次探测 CLI、T6 旧单位规则审计 CLI、T7/T8/T9 核验关闭；按窗口删除重建回滚快照并清理约 70GB 旧产物。2026-09-03 性能修复：E7 更新为统一 8GB/2线程/preserve=false 且 Web 进程禁止 memory_limit()；新增 D10（auto-update status 只读 + CLI skip_if_current）、D11（重量摘要 TTL 300s）。2026-09-04 冷归档分区复审：新增 D17（外部 Parquet 按年分区规范，reports/109）。2026-09-04 港股分红域：新增 S10（datacenter ≤2 req/s、禁 push2）、D18（hk_dividends schema v20/映射与写纪律/融资仍缺失）、D19（executemany date 参数内存病理与向量化写入范式）、D20（轮转记账失控与修复），D5 schema 版本更新为 20。2026-09-05 多指数 ERP + ETF 工作台：新增 S11-S16（乐咕月度与限流、申万 50000/页并发、THS httpx/QDII null、向量化批量泛化、S1 进程冻结），schema 版本 D5 更新为 23。2026-10-20 自动更新变慢事故：新增 S18（陈旧不整段重拉）、D24（全量替换 DELETE 约 10s+/股与正式库高水位）、C-LOG（长任务 CLI 必须配置 INFO 日志）；见 reports/114。2026-10-20 分红批量/S1 提速：新增 S19（TDX 逐股建连 5s 必须批量）、D25（读锁属主判定）、C-S1（S1 固定开销来源与最小成本）；见 reports/115。2026-10-30 自动更新原生崩溃恢复：新增 R1-R5（WER/faulthandler 取证、running 标记结算、scheduler 前置、retry due、活进程卡死残留）；二次复查追加 R6-R10（301677 股本门禁、价格 raw+qfq 成对 retry、archive 视图无 storage、readiness/快照/summary 三态区分、CNINFO 100 页递归进度盲区）；UI 复查追加 R11-R12（历史股本 done/total、就绪与更新中可并存）；见 reports/116。*。2026-11-12 自动更新日志复盘修复：R6 升级为分级门禁+自动补股本通道；新增 R13-R16（lineage 形态判据、遮蔽语义、missing 口径、发布门禁分流）、S20-S22（适配器错误分类、沪市股本腾讯回填、公告截断语义）、C-RETRY、P-PRICE、D26、O-READY、D27；见 reports/117。*。2026-11-13 复审二轮：新增 O-READY2、P-QFQ、P-BATCH、P-STATS、C-STATUS2、C-READY-T（探针三道闸、qfq 写入事实触发、攒批空闲判据、统计域逐股指纹、general 截断不算 partial、readiness/门禁阈值对齐）；见 reports/118。2026-11-14 数据包价值兑现审查：新增 D28-D33（派生表必须有重建触发、手工链清单、技术指标 qfq 连续依赖、有息负债口径、数据包文档硬编码、CSMAR 原始元数据未导入）；见 reports/119。2026-11-15 第二轮数据修复（reports/122）：新增 D40-D47（金融股必须用 companyType、`exchange_gain`=公允价值变动收益、qfq 后到强制重算、告警三级 block/disclose/inventory + 字段级遮蔽、冷库 Parquet 读写纪律、AH 只用腾讯 qfq 末根算"当前"、pypdf 依赖与季度不可用字段、GIL 崩溃环境事实与分块+抓写分离规避；D44 按 2026-11-15 清单收缩为 16 张、正式库尚未执行，D46 补 pypdf 仅在 .venv 与 `uv add pypdf && uv lock`，PDF 抽样结论见 reports/121）。。2026-11-15 PDF 方案作废：D46 改写为「除权日必须走结构化源（巨潮 stock_dividend_cninfo / 东财 stock_fhps_detail_em），禁止 PDF 解析；两家派息比例都是每 10 股，落库要 ÷10」，`app/core/pdf/dividend_parser.py`、`scripts/resolve_dividend_ex_dates.py`、`tests/regression/test_dividend_pdf_parser.py` 已删除，reports/121 标 superseded，现行方案见 reports/123。冷库清单同日由 16 张增至 17 张（`csmar_risk_factors` 补登记，`physical_switch: pending`，正式库切换待主控执行），见 D44。**2026-11-15 结构化分红源与冷库收官（reports/123）：新增 D48（除权日只走结构化源——巨潮 `stock_dividend_cninfo` / 东财 `stock_fhps_detail_em`；两家派息比例都是「每 10 股」，落库必须 ÷10；退市股 `is_listed=FALSE` 不删只保留，删除类分支执行前必须查 `is_listed`）、D49（现金金额未知绝不写 0，插入按 NULL；200541 2007-06-08 实况）、D50（冷库退役 ≠ 删除：`cold_archive_state` + 两条恢复命令；17 张清单唯一事实来源是 `config/cold_archive.yaml`）；D44 的「16 张 / pending」由 D50 覆盖（**17 张全部 `switched`**，包 `D:/vd-cold-archive-20261115-r17` = 17 张 / 4,619,914 行 / 411.4 MB、`--verify-cold` 通过、库内 17 视图 + 0 停车表）；D46 引用的 `reports/121` 已标 `superseded`，`pypdf` 依赖待办随之关闭。**2026-11-16 ROCE 可研 + DSL 括号缺陷（reports/128）：新增 C-DSL-PAREN（DSL 括号解析漏成 ParseTree → 抛 AttributeError 或被编译成字面量 NULL；`primary()` 解括号 + codegen fail-closed + `assert parse(...) is not None` 属假绿断言）、D51（ROCE 口径：EBIT=利润总额+财务费用、CE=流动资产−流动负债+固定资产净值、平均取期末与去年同期、(1)(2)(3) 三条护栏与已知局限）、O-DSLEXPR（期末口径 ROCE 的临时 DSL 表达式）、O-S1-LOCK（服务在跑时正式库无法被普通 open() 读，定向 pytest 的隔离跑法与官方 S1 的区别）。**2026-11-16 晚 更正（reports/129）：D51 全面改写** —— ROCE 的已动用资本是「总资产 − 流动负债」（= 净营运资本 + **非流动资产**），`reports/128` 把「固定资产」直译成 `balance_sheet.fixed_assets`(PPE) 是错的，该报告已标 `superseded`；新增 D52（字段名直译陷阱 + 加总类公式必须先跑恒等式自查 + 分布形状是口径正确性的一阶检验）；O-DSLEXPR 的表达式同步改为 `(…total_profit@TTM + …financial_expenses@TTM) / (…total_assets@LATEST - …total_current_liabilities@LATEST)`。**2026-11-16 ROCE 落地（reports/130）：D51 定稿为「CE = 总资产 − 流动负债、不剔现金、年报中位数、无护栏」，并补三条实测判据（PPE 漏油气资产 / 剔现金分母穿零 / 三口径对照只有 C 对得上原书标尺）；O-DSLEXPR 的临时 DSL 写法（`总资产−流动负债`，不剔现金）与正式口径一致，可继续作为无落库时的对照。**2026-11-16 投资大师指标调研（reports/131）：新增 I-ROCE5（分母五问）、I-NULLSEM（NULL 两种语义分野）、I-FINEXCL（金融股剔除必须进 SQL，用 sw_level1）、I-MCSTALE（689009 市值小 10 倍 = 派生表未随股本链重建）、I-GAPS（GDP/维持性capex/信用利差/beta·WACC/gross PPE 五个缺口）。**2026-11-16 ROCE 定稿（reports/132）：新增 I-ROCE6（术语≠列名）、I-CASHX（修正项在样本外变误差项）、I-ROCE7（筛选用有效年数不用上市年限）、I-CALIB（三列位并列）、I-GAP-CASH（缺拆出资金）。四次返工的教训：比例指标要用外部标杆校验量级，看到怪数先查数据缺口不要改公式。**2026-11-16 金融股排除依据 + ROCE 复盘（reports/131 §10-§11）：新增 I-FINEFF（金融股不能用营运资本型指标，只数占2.1%但市值占21.1%，该用 ROE/PB/净息差）与 I-KLIST（复合指标构建10步检查清单）。*

**2026-11-17 返工复盘（reports/133）：新增 E-SSOT / E-STATUS / E-DERIVED / E-DENOM / E-TZ / E-ISOLATE / E-GUARDSELF 七条反返工硬约束，并落成 `scripts/check_rework_guards.py`（RG1–RG4 静态门禁）+ 快照发布期派生列守卫 + `docs/skills/composite-indicator` Skill；同日修复 4 处私有 UTC+8 实现、4 处 `datetime.now(UTC).date()` 冒充「今天」、前端 2 处单位口径漂移。**2026-11-16 ROCE 窗口改造（reports/133）：新增 I-STRICTWIN（多窗口中位数必须拿满 N 年，不能用 7 年冒充 10 年）与 I-ROCE8（5/10/20 三窗口 + 门槛降到 5 年）。**2026-11-16 排名口径方案 C（reports/142）：新增 I-RANKMODE（排名改条件级下拉，筛选项 1126→196）、I-PCTUNIT（分位存 0–1 小数，声明 plain 会静默返回 0 只）、I-EXPANDREC（入口改写必须递归所有 dict/list）。**2026-11-16 指标标签中文化 + 耦合审计（reports/143）：新增 I-LABELCN（指标名必须含中文，display_name 与 label 不能各说一套）、I-COUPLING（参数后缀是过耦合信号，还剩 61 个）、I-COMPOSE（新需求优先用 DSL 复合指标而非加字段）。**2026-11-16 参数化字段收敛 + UI 截断审计（reports/143 §7-§9）：新增 I-PARAMCOL（参数后缀收成基名+参数，遮蔽要传播）、I-GRIDAUTO（Grid 自动放置+v-if = 轨道错位，n-select 要关 consistentMenuWidth）、I-SORTVER（排序混进规则版本属实现漂移，排序还影响 5000 行截断与 strict 过滤）。**2026-11-16 报告期错记与数据瑕疵（reports/146）：新增 I-DATE0101（CSMAR 44.9 万行 01-01 错记 + 修复脚本）、I-QTRDEP（季报无折旧摊销是源确实没有；小分母百分比会骗人）、I-ELIGNULL（布尔筛选标志不许留 NULL，否则双向漏筛）；并核实 reports/131 §9.2 的 9 个 P0 已全部修复。**2026-11-16 跨会话写租约与串行维护（reports/147）：新增 I-LEASE（正式库写入必须持租约，preflight 第五项）、I-WTPL（worktree 可共用正式库；Windows subprocess 解码坑）、I-PARTIAL（部分期次补采会误删其他期次——真实事故，已修 + 双测试）；并完成 44.9 万行 01-01 清理、员工数报告期修正、declare_date 回填 96.94%、2025-06-30 折旧摊销断档补齐。另新增 I-PRELIST：核实「早于上市日的报表」为误报（0 只断档>3 年），删了会误伤 61,405 行真实历史；教训是「百分比和看起来不对都不算证据，能证伪的判据才算」。**2026-11-16 英文字段名与不可用清单（reports/148）：新增 I-MERGED（修复必须合进用户分支并用主检出复验）、I-NASELECT（naive-ui fallbackOption 绕过 fieldDisplayName；载入时迁移旧排名字段）、I-UNAVLIST（改名≠不可用，按 reason 拆开）；另补齐 sw1_* 后缀标签、CSV 表头中文化、auto-update 写租约。*

## 23. 2026-11-25 DSL 单位量纲与筛选条件量纲（`reports/167`）

> 背景：用户问「蓝筹/白马怎么量化筛」，首轮规则实跑时暴露 unit 声明与存储口径漂移。
> 结论：`unit` 只描述**存储量纲**，不描述展示格式；两条筛选链路都必须按量纲比较。

| # | 约束 | 依据 |
|---|---|---|
| I-UNITSEM | **`unit` 只表示存储量纲，不表示展示形态**。五类：`pct`（小数百分比，0.2034 = 20.34%）、`percent`（百分数百分比，20.34 = 20.34%）、`ratio`（真倍数）、`CNY`、`count`。`pct` 与 `ratio` 同为「小数无量纲」，**维度等价**（`validator.DIMENSION_CLASS`）；`percent` 是**另一种量纲**，与它们差 100 倍，直接比较必须报错。存储口径真源是 `app/core/screening/field_units.py`，`ast_nodes.py::INDICATOR_METADATA` 只是镜像——加字段时两边必须同批改，棘轮见 `tests/regression/test_dsl_unit_dimension_classes.py` | `reports/167` §2.1–§2.2 |
| I-UNITDRIFT | **曾漂移 13 个指标**（`dividend_yield`、`revenue_yoy`、`net_profit_yoy`、`deducted_profit_yoy`、`*_cagr3/5`×6、`period_return`、`annualized_volatility`、`max_drawdown`）：声明 `percent` 实存小数 → `dividend_yield > ttm_dividend_yield` 判为合法、0.0255 > 2.55 恒假、筛出 0 只且无提示。已全部改为 `pct` | `reports/167` §2.1 |
| I-RIGHTFIELD | **条件 JSON 的字段对字段比较（`right_field`）新增量纲闸门**：`_magnitude_conflict()` 只拦已确证的 100 倍对（`pct` ↔ `percent`），不扩大到金额/股数（否则会误伤「每股股息 vs 每股价格」这类合法比较）。与 DSL 侧是同一个约束的两处实现 | `reports/167` §2.3 |
| I-PCTSCALE2 | **两种"分位"字段量纲不同，别混用**：①`*_stat_{N}y_percentile`（`research_statistics`，条件字段）存 **0–100**（正式库中位 19.275）→ 想筛"自身 10 年低位前 30%"要填 `<= 30`；②引擎 `rank_mode` 生成的 `*_percentile` 是 `PERCENT_RANK()` → **0–1**（见 I-PCTUNIT）。前端 `fieldInputUnit()` 对两者都是 `label='分位', scale=1`（原值输入），因此填错尺度会**静默返回 0 只** | `reports/167` §2.5；代码 `screening/engine.py` L1295–L1307 |
| I-CYCLIC | **周期股不该按"高 ROE + 高增长"筛，否则只会在景气顶部买它们**：周期股判据改用「ROCE 10 年中位（穿越周期）+ 自身 PB 10 年分位（位置）+ 低有息负债率（扛得住）+ 连续分红（现金流为真）」，**刻意不用 PE**（周期底部盈利被压低 → PE 反而高/为负）。实测该口径 13 只，与"成长白马"规则 37 只**重叠 0 只**，两套规则互补而非替代 | `reports/167` §4 |

## 24. 2026-11-25 `roce_latest` 可筛与白马股判据（`reports/168`）

| # | 约束 | 依据 |
|---|---|---|
| I-ROCELATEST | **`roce_latest` 自 2026-11-25 起是**可筛字段**（`SNAPSHOT_COLUMNS`）**：此前只在详情页当现况对照，导致「当期 ROCE 低于自身 10 年中位」在条件 JSON 里写不出来 —— 周期股判据只剩 PB 分位一个信号，**分不清「周期底部便宜」与「结构性衰退便宜」**。它与 `roce_*_median` 同为 `pct`（小数比例），可用 `right_field` 直接互比（`{"field":"roce_latest","op":"<","right_field":"roce_10y_median"}`） | `reports/168` §2 |
| I-WHITEHORSE | **「白马」两支都要求长期资本回报，不能只看当期 ROE**：成长支 `roce_10y_median≥15%`、周期支 `roce_10y_median≥10%` + `roce_latest<roce_10y_median`（不在景气顶）+ `pb_mrq_stat_10y_percentile≤30`（自身 10 年低位）+ 有息负债率≤35% + 连续分红≥8 年。实测 91 → 82 → 63 只。**代价**：`*_10y_median` 要求拿满 10 年年报，天然排除上市不足 10 年的公司（新生代白马需另建 5 年窗口支，而不是放宽 10 年窗口） | `reports/168` §3 |
| I-VARMEASURE | **收窄筛选规则必须在引擎里逐变体实测，不许用离线 SQL 估算**：`reports/167` §4 的「周期白马 13 只」就是离线近似派生字段得到的错值（真值 59），差点把规则调反。变体表要连"对照组"（只加单个条件）一起测，否则分不清是哪个条件在起作用 | `reports/167` §4、`reports/168` §3 |

## 25. 2026-11-26 个股研究的三个数据口径裁决（福耀评审暴露；`reports/169`）

> 背景：8 个大师视角 Agent 独立跑 SQL 评福耀（600660），第 9 个核验官重算后发现 **2/8 栽在同一个坑上、且都反过来指控"库里有 bug"**。
> 证据：`docs/evidence/fuyao-600660-2026-11-26.json`（脚本计算后写入，非手抄）。

| # | 约束 | 依据 |
|---|---|---|
| I-VALRAW | **历史估值分位只能用 `price_daily_raw`（不复权），禁用 `price_daily_qfq`**。前复权把累计派息从历史价格里扣掉（600660 于 2010-06-30：qfq 4.81 vs raw 8.90；累计派息 18.21 元/股）→ 历史市值被压到荒谬值（最低 0.2 亿 vs 真实 5.1 亿），负 PE、PB 0.11 等伪值随之出现，**当前分位被系统性抬高 20–27pct**。正确算法：`price_daily_raw.close` × `share_capital_history`（按 `effective_date` 区间取股本）÷ TTM 净利。`research_statistics` 用的就是这条链，可作 1:1 校验（实测 600660 当前 PE 分位 33.1%/19.9%/29.5%，与库内 33.06/19.88/29.45 一致） | `reports/169` §6；证据 JSON `checks.qfq_vs_raw` |
| I-HYIELD | **H 股股息率不能直接取 `ah_market_snapshot.h_yield_pct`，必须自算**：`hk_dividends` 对 03606 最新 `ex_date` 只到 2026-05-14（末期 1.20 元），缺 A 股 `dividends` 里 2026-09-24 的 1.00 元中期分红 → 库内 `h_yield_pct = 2.584%` 恰好等于 1.20÷46.438，**漏掉中期分红后低估约 45%**。同一行的 `a_yield_pct`（3.869%）是对的 → **一行内两个口径不一致**。正确值（2026-11-16，H 折人民币 46.438）：毛 4.737%、扣 20% 红利税 3.790%（同期 A 3.944%） | `reports/169` §4.4/§6；证据 JSON `facts.ah` |
| I-CSMARCOV | **`csmar_disclosure_metrics` 覆盖严重滞后（600660 最新只到 2025-03-31，落后 6 个季度），不能当"当期加权 ROE"引用**。本轮 6/8 份报告（含主控预置基线）把 `24.80%` 标成"2025 加权 ROE（csmar）"，而 24.80% 的真身是**期末口径**（93.12 ÷ 375.56 期末归母权益）；csmar 里 2024-12-31 加权 ROE 是 22.72%。引用 csmar 前先 `select max(report_date)`，且 ROE 必须标口径（加权 / 期末 / 摊薄） | `reports/169` §6；证据 JSON `checks.csmar_coverage` |
| ~~I-ACCRUALSQ~~ | **已证伪，勿再追**：核验官报「`indicator_ext.accruals` 近 12 期全部显示 −0.0（浮点精度丢失）」——主控复算该列近 8 期实为 −0.0300 / −0.0078 / +0.0185 / −0.0391 …，**是核验脚本自己 `round(x,2)` 造成的显示伪值，不是库缺陷**。登记于此以免下一个人重复排查 | `reports/169` §6；主控 `verify_defects.py` 实跑输出 |

## 26. 2026-11-26 周期资源股估值的四条口径裁决（紫金评审暴露；`reports/170`）

> 背景：8 个大师视角 Agent 独立评紫金（601899），**8/8 都在 ROCE 上用上个年报的旧值、8/8 都用峰值 DPS 算买点股息率、8/8 都用不同日期的 A/H 价比**；核验官自己也在正常化 PE 上少扣了一笔财务费用。四条都是"看起来很对、算出来差 8–130%"的类型。
> 证据：`docs/evidence/zijin-601899-2026-11-26.json`（脚本计算后写入）。

| # | 约束 | 依据 |
|---|---|---|
| I-ROCEDEF | **`roce_history.ebit` 的定义是「利润总额 + 财务费用」**（FY2025 实测 807.53+20.83=828.36 与表内 828.36 吻合），**不是**「利润总额 + 利息费用」。因此从 ROCE 反推归母必须走三扣：**先减财务费用 → 再扣税 → 再扣少数股东**。少扣财务费用会让正常化归母高约 2–4%（紫金：317.6 → 309.1 亿）。另：**正常化必须用当期 CE + TTM EBIT，不能沿用上个年报**——紫金 FY2025 的 `roce 24.39% / CE 3825.25 亿` 已过时，TTM ROCE 为 **30.08%**、CE 已升至 **4148.99 亿**，用旧值会把正常化盈利低估约 8%、正常化 PE 高估约 1.6x | `reports/170` §5/§7；证据 JSON `checks.roce`、`normalization` |
| I-MINORITYBASE | **「少数股东占比」必须写明分母**：紫金 2026 年 `27.8%` 是**少数股东损益/归母净利**，而 **少数/总净利 = 22.04%（TTM）**。两者差 6pct，拿去折 EBIT 会变成**双重扣减**（先扣利息再按归母口径折）。凡引用此类比例，一律写清 `x / 归母` 或 `x / 总净利` | `reports/170` §1/§7；证据 JSON `facts.ttm.minority_over_*_pct` |
| I-AHDATE | **A/H 比价必须同日**。`hk_price_daily` 的 H 行情常滞后 A 股数日（紫金滞后 12 天：H 最新 2026-11-13、A 到 2026-11-25），拿最新 A 价去比陈旧 H 价会得出"折价/溢价"的反向结论——紫金 8/8 报告据此得出"A/H 平水（−0.17%）"，而**同日快照（2026-11-16）A 溢价 14.65%**。正确做法：只用 `ah_market_snapshot` 的同一 `as_of` 行，或把两侧都折到同一交易日 | `reports/170` §4.4/§7；证据 JSON `checks.ah` |
| I-PEAKDPS | **周期股买点的股息率必须同时给「峰值 DPS」和「正常化 DPS」两个口径**。紫金 TTM DPS 0.80（peak）→ 3.48%，按 normalised EPS 1.1625 × payout 29.8% 只有 **0.346 → 1.51%**，**低于 10Y 国债 1.5914%**。8/8 报告只给峰值口径，使买点股息率被系统性高估约 2.3 倍；周期股在盈利顶部，峰值股息率是最不可持续的那个数 | `reports/170` §3/§7；证据 JSON `facts.dividends` |

## 27. 2026-11-26 股息率/净现金/分位/机构的四条口径裁决（美的评审暴露；`reports/171`）

> 背景：8 个大师视角 Agent 独立评美的（000333），核验官发现**集体口径在 4 处错**，其中 2 处反而对空头不利（把股息率与买点人为压低、把分位精度放大）。四条都是"看起来对、复现就不对"的类型。

| # | 约束 | 依据 |
|---|---|---|
| I-DPSATTRIB | **股息率与 payout 必须按「归属年度」聚合，不能用「近 12 个月除息窗口」**。美的 2025-11-18 有一笔 0.50 元中期分红，落在 TTM 窗口（2025-11-26~2026-11-25）之外，导致窗口内只捞到 2026-06-29 的 3.80 → 股息率 **4.04% / payout 61.1%**（错），而 **FY2025 归属 DPS = 0.50+3.80 = 4.30 → 4.57% / payout 74.7%**（对）。DB 的 `indicator_snapshot.payout_ratio` 与 `dividend_yield` 都是 TTM 窗口口径，**含中期分红的公司（2025 年起美的、福耀、紫金都是）一律要自算归属年度口径** | `reports/171` §7；证据 JSON `facts.dividends` |
| I-PCTPRECISION | **短窗口的历史分位不能当精确数引用**：美的 PE 3 年窗口只有 **37 个月**，**±1 个观测 = ±2.7pp**；同一配方月频得 97.3%、日频含披露滞后得 **89.2%**。引用分位必须同时给 **窗口长度 + 频度 + 区间**（如"3 年 89–97%"），并优先用 10 年窗口下结论（美的 PE 10 年 55–58% 才是稳的）。**单点分位差 8pct 不构成"贵/便宜"的方向性证据** | `reports/171` §1/§7；证据 JSON `checks.percentiles_monthly` |
| I-NETCASHPERIOD | **净现金必须同一时点同口径相减**。`reports/158` 用 **2025-12-31 的货币资金 852.5 亿** 减 **2026-09-30 的有息负债 708.4 亿**，得出"+144 亿"；同期同口径 2025 年末是 **+243.0 亿**，当期全口径是 **+569.7 亿**（差 4 倍）。资产负债表的时点型字段（现金、有息负债、交易性金融资产）禁止跨期拼装 | `reports/171` §7；证据 JSON `checks.net_cash` |
| I-INSTALLTYPES | **"机构撤退"必须看全类型持仓，不能只看基金**。美的 2026 年基金占流通比 10.85%→5.10%（真），但同期**保险 2.64%→6.05%**（1.81→4.17 亿股），是"公募换保险"而非单边撤离。`institution_holdings` 的 `holder_type` 有 基金/券商/保险 三类，**只查一类就下"聪明钱在跑"的结论会反向误导** | `reports/171` §7；证据 JSON `checks.institution` |

## 28. 2026-11-26 高派息公司估值的三条口径裁决（宇通评审暴露；`reports/172`）

> 背景：8 个大师视角 Agent 独立评宇通（600066），核验官抓出 8 处问题。其中两条是**高派息公司特有**的口径陷阱：100% 分红会让 PB 在除息后被动冲高，也会让"扣非/归母"的 YTD 与 TTM 差出 4pp。
> 证据：`docs/evidence/yutong-600066-2026-11-26.json`（脚本计算后写入）。

| # | 约束 | 依据 |
|---|---|---|
| I-PAYOUTPB | **高派息公司的 PB 会在除息后被动冲高，PB 分位必须用 as-of 净资产并标注除息窗口**。宇通 2026-05-15 派现 44.28 亿 → 归母净资产 162.25 → **129.76 亿**，PB 因此在 2026-07-30 冲到 **5.767**（10 年最高），而当时股价 33.80 **低于**今天的 32.00 之上的某些时点——**PB 新高不等于更贵，是分母更薄**。凡 payout > 80% 的标的，说"PB 创历史新高"之前必须先看当期是否有大额除息；正确表述是给"PB 处 X 年 Y% 分位"并注明当期净资产时点 | `reports/172` §7；证据 JSON `checks.pb_history` |
| I-YTDPURITY | **`扣非/归母` 必须标 YTD 还是 TTM**：宇通 2026 前三季 **97.3%**，但 **TTM 只有 93.0%**。8/8 报告在 TTM 语境下引用 97.3%，高估利润纯度 4.4pp。凡引用该比率，写成"9M 97.3% / TTM 93.0%"两个数，或明确写口径；**利润质量的趋势判断可以用 YTD，估值判断必须用 TTM** | `reports/172` §7；证据 JSON `facts.ttm.ded_over_parent_*` |
| I-EXTDATAMARK | **报告引用库外数据必须显式标注来源与获取方式**。`reports/153` 把"2026 年 1–10 月销量 33,885 辆（−7.4%）"和"国内 6 米以上份额 28.70%"写进数据包语境而未标注，后续读者无法区分"库内事实"与"外部引用"。规则：正文凡出现库内不存在的数据，句末必须带 〔外部来源：xxx / 日期〕；`DATA_COOKBOOK` 的"库内没有的东西"清单是判据 | `reports/172` §6；`reports/153` 附录 |

## 29. 2026-11-26 送转/现金/缺失科目三条口径裁决（公牛评审暴露；`reports/173`）

> 背景：8 个大师视角 Agent 独立评公牛（603195），核验官抓出 **17 条问题**。其中最重的一条是 `reports/160` 的**整个派现表算错了 40–48%**——它把名义 DPS 乘以后来的（更大的）股本，于是在三年三次转增的公司上，把"分红每年在涨"读成"连砍三年、分红率 >100% 超发"。

| # | 约束 | 依据 |
|---|---|---|
| I-BONUSADJ | **送转公司的 DPS 跨年比较必须先复权到同一股本，或用「实派分红总额 ÷ 当年归母净利」算 payout**。公牛 2022→2025 名义 DPS 3.30→3.10→2.40→1.90 看似连砍三年，但同期做了三次转增（1.48×1.45×1.40 = 3.0 倍股本）；复权到今日股本是 **1.10→1.53→1.72→1.90（每年在涨）**，分红总额 19.84→27.64→31.01→34.35 亿（+73%）。正确做法：`payout = dividend_per_share × 除息日前一日 total_shares ÷ 当年归母净利`（用 `share_capital_history` 的 `effective_date < ex_date` 取**除息前**股本，不是除息当日的） | `reports/173` §7；证据 JSON `checks.dividend_bonus_adjust` |
| I-EXROCE | **报表 ROCE 与经营 ROCE 必须成对给出**。`roce_history` 的 CE = 总资产 − 流动负债，**含全部现金类资产**；对"账面富裕"公司（公牛 CE 172.69 亿里 162.24 亿 = **93.9%** 是货币资金+交易性金融资产），报表 ROCE 28.82% 会把经营回报低估一个数量级——剔现金后经营 ROCE 点估 **460%**（区间 155%–460%，取决于是否扣渠道应付）。同时注意：**"ROCE 单调下降"这种断言必须先数上升年数**（公牛 11 年里有 2 个上升年，"单调"不成立） | `reports/173` §7；证据 JSON `checks.roce_dual` |
| I-MISSINGROWS | **`income_statement` 缺三行：其他收益 / 公允价值变动收益 / 资产处置收益**。凡做单季归因（"断崖是不是一次性"这类判断），这三行缺失会产生残差——公牛 2026Q3 的残差是 **0.4724 亿**，约占单季归母跌幅的 20%，足以把"无一次性科目"的结论推翻。规则：做归因时先把残差显式算出来并命名（"未能归因的 X 亿"），不许默认它为零 | `reports/173` §7；证据 JSON `checks.q3_attribution` |

## 30. 2026-11-26 每股口径/分红字段/前复权负价三条裁决（神华评审暴露；`reports/174`）

> 背景：8 个大师视角 Agent 独立评中国神华（601088），核验官抓到两处**新的库内缺陷**，加上一条**跨票通用**的每股口径陷阱。神华 2026 年因收购增发，股本从 198.69 亿股增至 216.89 亿股，把这三条问题同时放大暴露了出来。

| # | 约束 | 依据 |
|---|---|---|
| I-EPSWEIGHT | **`income_statement.basic_eps` 是「当期加权股本」口径，不是今日股本口径，禁止跨期直接比较或乘今日股本**。神华 2018–2025 的 `basic_eps ÷ (归母÷今日股本)` 恒为 **1.0917**（= 216.894 ÷ 198.685，因 2026 年增发 9.2%）。用它乘今日股本算 PE 会高估 9.2%（神华 19.31 → 17.7）。**规则：PE、每股分红、每股 FCF 一律自算「金额 ÷ 今日总股本」，`basic_eps` 只作"当期报表披露值"引用**；跨年比较 EPS/每股股息必须先复权到同一股本（与 §29 `I-BONUSADJ` 同族） | `reports/174` §7；证据 JSON `checks.basic_eps_trap` |
| I-SNAPSHOTPAYOUT | **`indicator_snapshot.dps` 与 `payout_ratio` 只取「最近一笔分红」，而同表 `dividend_yield` 用的是完整 TTM 分红——同一行内两个口径，payout 会被严重低估**。神华实测：`dps=1.03`、`payout_ratio=38.38%`，而真实 FY2025 DPS **2.01**（0.98 中期 + 1.03 末期）、payout **79.1%**；同行的 `dividend_yield=3.88%` 却是对的（2.01/51.82）。**凡一年内派息 ≥2 笔的公司（神华/美的/宇通/公牛都是），`dps` 与 `payout_ratio` 两个字段一律不可直接引用**，必须用 `dividends` 表逐笔 × 除息日股本自算。这是 §27 `I-DPSATTRIB` 的升级：那一条讲"窗口"，这一条讲"**字段本身只存了一笔**" | `reports/174` §7；证据 JSON `facts.dividends.defect` |
| I-QFQNEG | **`price_daily_qfq` 会出现 0 或负价，负价票禁止用于任何比率计算**。前复权在"累计分红超过历史价格"时会把早年价格压到 0 以下——神华有 **1,432 行负价（最低 −9.55 元）**，全库至少 6 只票各 3,700+ 行负价（600809 汾酒 5,192 行、000651 格力 4,558 行、600188 兖矿 4,219 行…）。用 qfq 算市值/PE/PB 会**符号翻转**：神华用 qfq 算分位会把 10 年 PE 分位从 **97.5% 推到 100%**。这是 §25 `I-VALRAW` 的最强实证——**估值分位一律 `price_daily_raw`，qfq 只可用于画 K 线趋势图** | `reports/174` §7；证据 JSON `checks.qfq_defect` |

## 31. 2026-11-26 破净股三条判据裁决（大秦评审暴露；`reports/175`）

> 背景：8 个大师视角 Agent 独立评大秦铁路（601006），遇到本轮第一个**真破净股**（PB 0.593）且 **PE 同时在 10 年 96% 分位**。核验官把"破净"从一句感觉变成了可复算的门槛，同时推翻了一条被 8 份报告当成事实的断言。

| # | 约束 | 依据 |
|---|---|---|
| I-BROKENBOOK | **破净（PB<1）本身不是买入理由，必须反解"市场隐含要求的 ROE"**。恒等式 `PB = PE × ROE`：大秦 0.593 = 17.75 × 3.34%，**破净的全部内容是 ROE 从 ~10% 掉到 3.34%**。可复算判据：`所需 ROE = PB × (r − g) + g`。大秦在 r=8%、g=0 时**需 ROE ≥4.75%（归母 78.1 亿）**，g=2% 时需 **5.56%（91.5 亿）**；实测 TTM 3.34%（55.0 亿）/ 2026 年化 4.72%（77.65 亿）/ 加回 241 亿摊销 5.03% —— **差 0.03–0.53pp，现价 4.94 ≈ 公允价 4.91，安全边际恰为 0**。凡破净标的，一律给出"价格 × 隐含要求 ROE"对照表（大秦报告 §4 那张表），**不许把 PB 高低单独当便宜/贵** | `reports/175` §2、§4；证据 JSON `normalization.value_trap_test` |
| I-WACCLABEL | **"ROCE < 资金成本"必须标注资金成本是怎么算出来的，否则就是伪装成事实的假设**。大秦：库内 `stock_beta` 500 日 beta 仅 **0.155**（R²=0.022）→ CAPM CoE **2.45%** → ROCE 4.28% **反而高于它**；只有用 build-up（1.59% + ERP 5.0–6.5% = 6.59%–8.09%）或"我要求 8%"才得出"低于资金成本"。**规则：写"低于资金成本"必须同句给出 r 的来源与数值；用 CAPM 时同时报 beta 与 R²**（低 R² 的低 beta 会把 CoE 压到荒谬的水平） | `reports/175` §6 第 1 条；证据 JSON `checks.wacc_debate` |
| I-BUYBACKSCAN | **资本配置分析必须扫 `buyback_events`，不能只看分红与并购**。大秦有一笔 **20 亿元注销式回购**（3.8746 亿股 / 均价 5.161 元 / PB 0.620，与 `paid_in_capital` 逐位吻合）——**8 份大师报告全部漏掉**，而它是过去三年唯一一次"把钱还给股东而非买资产"，直接改变"管理层只会拿钱买资产"的判断。规则：凡评价资本配置，三件事都要扫：`dividends` / `buyback_events` / 大额投资现金流 | `reports/175` §6 第 6 条；审计 §〇 第 6 点 |
| I-DILUTIONREAD | **转债/增发摊薄必须与 DPS 变化同时读**。大秦股本 2022→2025 **+35.5%**（148.67 → 201.47 亿股，转债转股），同期 **DPS 0.48 → 0.22（−54%）**——"每股分红砍半"里有一部分是摊薄、不是政策转向；真正的政策信号是**分红总额 −41%**。规则：报"分红下降"时给三个数（DPS、股本、分红总额），只给一个就是误导 | `reports/175` §1、§6 |

## 32. 2026-11-26 特许经营权四条定价裁决（宁沪评审暴露；`reports/176`）

> 背景：8 个大师视角 Agent 独立评宁沪高速（600377），本轮第一次遇到**核心资产到期归零**的公司（575.5 亿无形资产＝收费公路特许经营权，占总资产 54.5%）。核验官抓出 8 份报告的共同方法论错误（5 份把企业价值当股权价值），并纠正了一条被广泛当事实的断言。

| # | 约束 | 依据 |
|---|---|---|
| I-EVEQUITY | **用经营性/无杠杆现金流折现时，必须扣净负债与少数股东权益，不许直接除以股本**。宁沪 8 份报告里 **5 份**把 FCFF 年金现值直接 ÷ 50.38 亿股得每股价值，漏了 **286–335 亿净负债（−6.04 元/股）** 与 **141.6 亿少数股东权益（占归母 24.2%，只贡献 4.9% 利润）**——这会让估值系统性高估 40%+。规则：DCF 出来先写三个数：**EV、净负债、少数股东权益**，再谈每股价值；`equity = EV − net_debt − minority` | `reports/176` §6 第 1 条；审计 §〇 |
| I-CONCESSION | **特许经营权/收费权类无形资产必须按"有限期 + 零终值"折现，永续假设要单独标为上界**。宁沪 575.5 亿路权到期**无偿移交政府、残值零**；有限期口径（15–32 年 × 6%–9%）合理价值 **2.78–8.27 元**，永续 g=0 是 8.46 元，**永续 + g=2% 才 14.04 元 ≈ 现价 14.41**。即：现价把"永久续期 + 温和增长"两件库内无法证实的事一次付清。另注意年限有**两个算法**：用总 D&A 26 亿得 22.1 年，只用无形资产摊销 **18.23 亿**（其余 7.67 亿是固资折旧）得 **31.6 年**——必须说明用哪个。**有形净资产 = 归母权益 − 无形资产 = −133 亿（每股 −2.64 元）**，这类公司 PB 没有清算地板 | `reports/176` §2、§6 第 4 条；证据 JSON `normalization.anchors` |
| I-CONSTRUCTREV | **营收里含"建造期收入"时必须剔除后再算任何营收比率**。宁沪 2025 年营收 202.89 亿里 **81.56 亿（40.2%）是建造期收入/成本**（新收入准则下代建服务对称确认，几乎不产生利润）→ 真通行费收入只有 **95.55 亿**，两年 CAGR **+0.23%**；真实营收 126.96→121.34 亿（**−2.24%/年**）。**`revenue_cagr5 = +20.4%` 完全是这个科目 + 地产并表造成的幻觉**。规则：`business_breakdown` 出现"建造期收入/成本"科目的票，PS、营收增速、毛利率一律用剔后口径，并同时给两个数 | `reports/176` §1、§6；证据 JSON `checks.toll_vs_construction` |
| I-ROEDENOM | **`indicator_snapshot.roe` 是平均权益口径，用 `PB = PE × ROE` 校验时必须换成期末权益口径**。宁沪：`15.75 × 10.42%（期末）= 1.641` ✓，而用快照 `roe=10.91%（平均）` 算得 **1.718 ≠ 1.641**。这是三个独立 Agent 都撞到的同一个错。规则：恒等式校验一律自算 `归母TTM ÷ 期末归母权益`；顺带 **`business_breakdown` 同一科目在 `type=1` 会有重复行**（宁沪 2024 年通行费重复计成 190.6 亿），求和前必须按 `(report_date, item_name)` 去重 | `reports/176` §6 第 3、5 条；证据 JSON `checks.roe_identity` |

## 33. 2026-11-26 有息负债完整性与重资产清算三条裁决（海螺评审暴露；`reports/177`）

> 背景：8 个大师视角 Agent 独立评海螺水泥（600585），遇到九家里**破净最深**的一家（PB 0.5001，全史 1.3% 分位）。核验官抓到一处**主控自己写错、且 5/8 份报告同错**的口径漏项，并第一次把"破净"折算成可比的清算价值。

| # | 约束 | 依据 |
|---|---|---|
| I-IBDCOMPLETE | **有息负债必须含「一年内到期的非流动负债」，否则净现金会系统性虚高**。海螺基线只取"短期借款+长期借款+应付债券+租赁负债"=208.45 亿，漏了**一年内到期非流动负债 46.55 亿** → 净现金 **216.7 虚高至应报 170.2 亿**、剔现金 PB **0.436 → 0.4508**、EV **732.1 → 778.63 亿**、EV/归母 **16.1x → 17.11x**（偏乐观 6.3%）。⚠️ **`balance_sheet` 表里没有这个独立字段**（候选列只有 `total_non_current_liabilities`），必须从年报附注或现金流量表"偿还债务支付的现金+筹资活动"反推，并在报告中标明来源。凡算净现金/EV/剔现金 PB，先把有息负债的**四个来源逐个列清** | `reports/177` §6 第 1 条；证据 JSON `checks.net_cash_correction` |
| I-LIQVALUE | **重资产破净股必须给"归母清算价值"这一条硬底线，不能只给 PB 分位**。海螺按"乐观可变现价重估全部资产 − 全部负债 − 少数股东权益"= **862.6 亿 = 16.35 元/股**，**低于现价 17.98 约 9.1%** → 现价已站在清算价值之上。撑住 PB 0.5001 的是 **903 亿固定资产（水泥窑炉，拆除残值近零）+ 373 亿矿权，合计占归母权益 67%**，而这是**需要继续投钱才能维持**的资产，不是可变现资产。规则：破净标的必须同时给 ①PB 分位 ②剔现金 PB ③**归母清算价值** 三个数，缺一个就可能把"本金收不回来"读成"打了五折" | `reports/177` §2、§6 第 2 条；证据 JSON `checks.liquidation` |
| I-EARNQUALITY | **单季利润必须做"经营性 vs 财务性"拆分**，否则会把投资收益当主营。海螺 2026Q3 归母 2.16 亿，而**利息收入+投资收益合计约 3.08 亿 > 归母** → 主营接近盈亏平衡；**2026Q2 归母 10.59 亿里有 7.09 亿是投资收益（67%）**。同时 `CFO/净利` 这个指标在**少数股东损益为负**时会被统计放大：海螺 TTM ÷合并净利 41.32 = 3.19、**÷归母 45.51 = 2.89、2025 年报口径仅 2.05**。规则：报"利润质量高"必须同时给 ①扣非/归母 ②单季财务性收益占归母比例 ③CFO÷**归母**（不是合并净利） | `reports/177` §6 第 3、4 条；证据 JSON `checks.q3_quality`、`facts.ttm` |

## 34. 2026-11-26 有限地权 / PB 判据 / cookbook 偏差四条裁决（国贸评审暴露；`reports/178`）

> 背景：8 个大师视角 Agent 独立评中国国贸（600007），遇到十家里**质量最高**的一家（ROCE 15.38% 且十年上行、零负债、毛利 58%、capex/净利 6.7%）。核验官给出一个罕见的结论：**21.68 元既不是便宜价也不是贵价，它是 8% 要求回报下的公允价**；同时抓到一条**主控自己的流程缺陷**。

| # | 约束 | 依据 |
|---|---|---|
| I-LANDTERM | **土地使用权/特许经营权必须用「有限期 + 零终值」折现，永续假设只能作上界**。国贸：把"永续"换成"27 年地权"，8% 要求回报下公允价从 **19.86 掉到 16.69（−16%）**；反解现价 21.68 → **要求回报只有 5.01%**。这是本票真正的风险点，比"PB 太高"重要得多。规则：凡 `intangible_assets` 里是土地使用权/收费权/特许经营权的标的，DCF 期限先写"剩余年限"，并从**无形资产余额 ÷ 年摊销**反推（国贸 4.17 亿 ÷ 0.15 亿 ≈ 28 年），库内无明细时必须标〔推算〕 | `reports/178` §2、§6；证据 JSON `normalization.anchors` |
| I-PBJUDGE | **PB 贵不贵可以定量算：`PB = (ROE − g) / (r − g)`，其中 g = SGR = 留存率 × ROE**。国贸：SGR = 12.34% × 12.76% = **1.57%** → r=8% 合理 PB **1.74**、r=9% → 1.51、r=10% → 1.33，**现价 2.266 只有在 r ≤ 6.5% 时才不贵**（6.5% 对应 PB 2.27）。另有一条重要推论：**资产重估对 PB 判据完全无效**——把投资性房地产按 3x 重估，PB 从 2.266 降到 1.22、ROE 从 12.86% 降到 6.86%，**PE 一动不动**。所以"成本法资产被低估"不能当买入理由，除非公司真的卖 | `reports/178` §2；证据 JSON `normalization.fair_pb` |
| I-COOKBOOKBIAS | **DATA_COOKBOOK 不许给带方向的结论性数字**。本轮 cookbook R4 给了"cap 4.5%–6.0% → 30.6–43.5 元"的示范表，结果 **8 份报告里 6 份引用了同一个「cap 5.5% → 33.6 元」的 NAV 数字**，把它当独立发现；**两份"买"票实际同源，不构成 2 个独立证据**。规则：cookbook 只写**取数配方、口径、陷阱、以及"库内没有什么"**；凡出现"某法算出某个价格"，下一轮必须删掉——否则 8 个 Agent 的独立性会被主控的框架预设污染 | `reports/178` §6.2；证据 JSON `checks.cookbook_bias` |
| I-IBDCOMPLETE-FIX | **§33 `I-IBDCOMPLETE` 的字段位置需更正：「一年内到期的非流动负债」在 `balance_sheet_ext.non_current_liab_due_1y`，不在 `balance_sheet`**。国贸该项 = **3,271,376 元（0.033 亿）**；海螺缺的那 46.55 亿用这张表本来就能取到。规则：算有息负债时**两张表都要查**——`balance_sheet` 给短期/长期借款、应付债券、租赁负债；`balance_sheet_ext` 给一年内到期非流动负债 | `reports/178` §6.3；证据 JSON `checks.ibd_field_fix` |

## 35. 2026-11-26 快照同比字段 / 前复权股本伪影 / 净现金归属三条裁决（海康评审暴露；`reports/179`）

> 背景：8 个大师视角 Agent 独立评海康威视（002415），遇到十一家里第一次「PE 全史 1.1% 分位 + 盈利创历史新高」的组合。核验官在验证这个极值时，抓出一条**影响此前全部十一份报告**的字段口径错误，以及一条会**伪造历史极值**的价格×股本错配陷阱。

| # | 约束 | 依据 |
|---|---|---|
| I-SNAPSHOTYOY | ⚠️ **`indicator_snapshot.revenue_yoy` / `net_profit_yoy` / `deducted_profit_yoy` 不是同比，而是「TTM ÷ 最新年报 − 1」**。海康：快照 `net_profit_yoy = 0.253059`，而 177.876/141.954−1 = **25.306%**、1,007.94/925.08−1 = **8.958%**（四位小数精确吻合）；**真实 TTM 同比是归母 +34.87%、营收 +8.08%**。后果：**凡是增速本身在加速的公司，这个字段都会系统性低估加速度**（本次低估 9.6pp）。规则：**任何"同比"必须自算 `TTM(t) ÷ TTM(t−1) − 1`**（用 `FY(t−1) + YTD(t) − YTD(t−1同期)` 两种 TTM 相除）；快照里这三个字段只能读作"TTM 相对上一年报的增长"，不能读作同比。**这是范围最广的一条，§25–§34 期间所有报告凡引用该字段处均需按此重读** | `reports/179` §6 第 1 条；证据 JSON `checks.snapshot_yoy_defect` |
| I-QFQSHARES | **前复权价 × 未复权股本 = 伪造历史极值**。海康两位 Agent 引用"2016-05 PE 13.98、2013-07 的 16.6"作为"历史更低估值"的证据，实际是 **qfq 价 ÷ 当期股本** 的伪影（同法可得 2011-04 的 2.45，荒谬到自证）。**正确值：2016-05 = 21.59、2013-07 = 33.18**；全史 186 个月末只有 **2022-08-31 的 17.52** 与 **2026-09-30 的 16.72** 低于今天的 17.63——**PE 17.63 是 16 年第 3 低，真极值**。后果：**伪影把多头最强的证据（真极值）削弱成了"方向对、幅度偏乐观"**。规则：历史分位一律 `price_daily_raw`（不复权）× `share_capital_history` 当日股本；**绝不可 qfq 价配未复权股本，也不可 raw 价配今日股本** | `reports/179` §6 第 2 条；证据 JSON `checks.qfq_artifact` |
| I-NETCASHSCOPE | **净现金/剔现金 PE 必须说明"是否扣少数股东权益"**。海康净现金有四个合法口径（317.02 含租赁+一年内到期 / 320.16 / 327.93 / 331.07，对应剔现金 PE 15.84/15.83/15.78/15.77），**其中约 92.71 亿属少数股东权益**，严格归母口径只剩 **224.31 亿（市值 7.2%）**，剔现金 PE 从 15.84 变 **16.37**。8 份报告全部按 317 亿的 100% 使用。规则：报净现金/剔现金 PE 时，若 `minority_interest` 占权益 >5%，必须同时给"合并口径"与"归母口径"两个数 | `reports/179` §6 第 7 条；证据 JSON `checks.net_cash` |

## 36. 2026-11-26 双低分位拆解 / 留存质量 / 账上现金回报三条裁决（晨光评审暴露；`reports/180`）

> 背景：8 个大师视角 Agent 独立评晨光股份（603899），遇到十二家里**"便宜的样子"最像便宜**的一家（PE 全史 4.9% 分位 + PB 全史 4.2% 分位 + 净现金 27.5% 市值）。核验官用一条恒等式证明：**这两个低分位是同一个事实的两种写法**；并第一次把"payout 之后的留存质量"量化成估值折价。

| # | 约束 | 依据 |
|---|---|---|
| I-DOUBLELOW | **PE 与 PB 同时处于历史低分位时，必须先用恒等式拆解，禁止当作两个独立信号**。晨光：`PB 7.50（全史中位）× ROE 21.4%→14.6% 的 0.6833 × PE 35.12→16.17 的 0.4607 = 2.361` —— **PB 的 4.2% 分位 100% 可由"ROE 掉了 32%"与"PE 掉了 54%"解释**，它不提供任何 PE 之外的新信息。规则：凡"PE 与 PB 双低"，先写 `PB = PE × ROE` 的拆解，只有当 **ROE 稳定或上行**时，"双低"才是两个信号；若 ROE 在下行，双低只是"生意变差"的两种写法 | `reports/180` §2；证据 JSON `checks.double_low_decomposition` |
| I-RETENTION | **必须用"增量 ROCE = ΔEBIT ÷ ΔCE"检验留存利润的质量**，并把它折成估值差。晨光：`2021→2025 增量 ROCE = **−4.75%**`、`2023→2025 = **−14.26%**` —— **公司留了 30% 利润（payout 69.7%），拿去做的增量投资回报是负的**。量化后果：**"零增长合理价 23.2"只在 100% 分红假设下成立；70% payout + −4.8% 增量回报下合理价是 16.5–18.2 元**。另一面：**剔现金盈利收益率 8.5%，但股东实际拿到的现金回报只有 5.96%**（股息 4.31% + 回购 1.65%），差的 **2.5pp** 就是资本配置折价。规则：凡 payout <90%，必须算增量 ROCE 并给出"全额分红价"与"实际 payout 价"两个估值 | `reports/180` §2；证据 JSON `checks.incremental_roce`、`checks.cash_return_gap` |
| I-BASEPEAK | **"历史峰值"必须用 `order by parent_net_profit desc limit 3` 机械确认，不能凭印象**。晨光基线手册（主控自己写的）标"2021 峰值 15.18"，实际 **2023 年 15.27 才是峰值**；**8 份报告 7/7 全部沿用该错**，导致"距峰值跌幅"从 −13.9% 被算成 −13.4%。同类还有：**FCF 19.2 亿含一次性营运资本释放**（自建 capex 滚算 5.61 亿 → 17.2 亿，剔一次性后约 13.9 亿，收益率从 9.0% 降到 6.5%）；**真实 TTM 扣非同比 +0.52%** 而非 −3%；**"校边店 8 万家"是外部假设**（库内 `company_profile` 为"近 7 万家零售终端 + 900 余家零售大店"）。规则：凡写"峰值/历史新高/FCF/N 万家"，必须给出该数字的 SQL 或表名字段 | `reports/180` §7；证据 JSON `checks.peak_correction`、`checks.baseline_errors` |

## 37. 2026-11-26 双杀判定 / 新钱污染净现金 / 核心品类四条裁决（东鹏评审暴露；`reports/181`）

> 背景：8 个大师视角 Agent 独立评东鹏饮料（605499），遇到一个"看起来是戴维斯双杀"的样本。核验官证明 **"双杀"这个前提本身不成立**（只杀了估值腿，E 腿仍 +9.56%），并抓到主控手册的一处**事实错误**（把 A+H 写成纯 A）。

| # | 约束 | 依据 |
|---|---|---|
| I-SINGLEKILL | **必须区分"双杀"与"单杀"**。东鹏：PE 从 95.9x 杀到 16.96x（**−82%**），而 TTM 归母仍 **+9.56%** —— **只杀了估值腿，E 腿未杀**。所以现价定价的不是"已经便宜"，而是"**E 腿会不会被杀**"。规则：报"戴维斯双杀"前先算两条腿各自的变化方向；**只有 PE 与 E 同向下降才是双杀**；若 E 仍在增长，则必须改为"单杀 + E 腿风险"，并把估值锚换成"正常化 E 的可持续性"而非"历史分位"。东鹏实测：市场正好按 `TTM 47.99 亿 × 17.0 = 816 亿 ≈ 市值 814.2 亿`（误差 0.2%）定价，隐含 **g = 6.6%**，而最新三季营收同比是 +21.5% / +11.3% / **+0.75%** | `reports/181` §2；证据 JSON `normalization.single_kill_not_double` |
| I-FRESHCASH | **净现金若含"刚融来的钱"，剔现金 PE 会系统性失真，必须拆两道口径**。东鹏 2026Q1 有约 **98.85 亿股权融资**（H 股 IPO，筹资净流入 100.10 亿，股本 5.2001→5.6477 亿股）→ 净现金 140.44 亿（17.25% 市值）里**大部分是新钱**；剔现金 PE 14.04 是"用发新股买便宜"。**只剔经营性净现金 41.59 亿 → 剔现金 PE 16.10x**；按融资前口径 EV≈831 亿、PE≈17.3。且 **2026 年 CE 从 99.11 升到约 196 亿 → ROCE 会从 61.82% 腰斩到 ~31%**（会计性回落，非经营恶化）。规则：`cash_flow.cf_from_financing` 出现 >净利润 50% 的单季净流入时，必须同时给"含新钱/不含新钱"两个剔现金 PE，并检查 CE 突变对 ROCE 的影响 | `reports/181` §6 第 2 条；证据 JSON `checks.h_share_ipo` |
| I-ENERGYCORE | **总量增长 ≠ 核心品类增长**。东鹏 2026H1 总营收 **+15.9%**，但**能量饮料本体只有 +6.89%**（83.61→89.37 亿，占比 77.87%→71.82%）；增量全靠新品补位（茶饮料 **0→10.58 亿**、电解质 +11.99%）。**"渗透见顶 vs 竞争受挫"的判断必须落到核心品类，不能看合并数。** 规则：凡有分部表，必算"核心品类同比"与"占比变化"，并与合并增速并列报出 | `reports/181` §6 第 4 条；证据 JSON `checks.energy_growth` |
| I-AHVISIBLE | **"无 A/H 记录"必须用 `count(*)` 落数，不能凭印象**。东鹏手册写"库内 `ah_market_snapshot` 为 0 行 → 按纯 A 处理"，实际**有 1 行**（`hk_code 09980`、H 股 5,818 万股、**A/H 溢价 29.47%**、H 股息率 6.46%/税后 **5.17% > A 税前 4.96%**）。这条错误直接改变了结论——**同一份分红，H 便宜 22.8%**。规则：写"无 A/H"前必须跑 `select count(*) from ah_market_snapshot where stock_code=?` 并把结果写进手册；同时注意 A/H 会随新上市而新增，**任何 30 天以上的旧结论都要重查** | `reports/181` §6 第 1 条；证据 JSON `checks.ah` |

## 38. 2026-11-26 库外数据强制令 / 资源股估值框架 / 单边上涨检验（紫金第二轮暴露；`reports/182`）

> 背景：用户指出三点实质问题：① 把"'库内没有'当终点"是失职，应先派侦查员去库外抓；② 紫金历史股价近似单边上涨，强行套周期框架会难买入，应检查是什么对冲了周期性；③ 一家一家做，不要 8 个 Agent 一次处理多家。本轮据此重建流程：**侦查（web）→ 八大师重审 → 核验官重算**。

| # | 约束 | 依据 |
|---|---|---|
| I-WEBMANDATE | **"库内没有"只是起点，不是终点。凡在报告里写〔行业常识/假设〕的地方，必须先派侦查员用 web/HTTP 抓一遍原始出处（公司公告、交易所、券商研报、行业协会、政府数据），抓不到才允许保留假设，并必须写明"抓了哪些来源、为什么仍拿不到"。** 紫金实测：6 个侦查员补齐了股价 12 年年度序列、产量与 12 个在建项目、C1/AISC 成本曲线分位、铜金价格峰值与现价、卖方一致预期、全球矿业估值方法论 —— 这些**全部是 reports/169-181 里被写成"假设"的东西**。注意：子 Agent 的 `web_search` 可能返回 HTTP 401（环境级故障），此时改用 `urllib` + 浏览器 UA 直接抓页面，同样能通 | `reports/182` §6；证据 JSON `checks.web_tool_status` |
| I-CYCLICALFRAME | **资源类（矿业、油气、有色）不能用 PE / PB 定价**，必须用 **EV/EBITDA 或 P/NAV**。紫金：`PB` 在矿业里**没有储量含义**（同样账面净资产，剩 8 年的矿与剩 30 年的矿价值差几倍）；170 用「PB 1.65x」当主买点，换成行业语言后 **13.20 元 = 5.42x 正常化 EV/EBITDA / 2.80x TTM，低于全球铜矿股倍数最低的 Teck（7.5x）约 28% —— 这是危机定价，不是周期股定价**。规则：凡资源股，先算 EV/EBITDA，再与全球同业区间（大摩给矿业 7–15x、UBS 给铜行业 2027E 均值 6.5x）对比；**禁止仅用 PE/PB 下结论** | `reports/182` §1.1 |
| I-SINGLESIDED | **"单边上涨"必须用「年度收益 + 年内最大回撤」双指标检验，两者常给出相反答案**。紫金 12 年：9/12 年上涨、2019–2025 七连阳（年线重心层面"单边"成立约 75%），但**年内回撤中位数 −28.4%、均值 −30.8%、7/12 年超 25%、5/12 年超 35%、无一年浅于 −16%**（持有体验层面只成立约 20%）；年度涨跌标准差 49.1%，是均值的 1.8 倍。**综合成立度 35–40%**。规则：说"单边上涨"必须同时给这两组数；**只在年线上看到"长得像"，不代表任何时点买入都能持有**。且要区分"周期成长股"（cyclical grower，产量扩张驱动，可用 EV/EBITDA × 未来产量）与"纯周期股"（均值回归，必须用跨周期平均利润） | `reports/182` §1.2；证据 JSON `checks.single_side_rise_test` |
| I-SPOTPERMANENT | **用现价反解"市场隐含了什么商品价格"，比争论"贵不贵"更有用**。紫金核验官反解：**22.97 元 = 「金 3,584 美元/铜 11,857 美元（正好今天的现货）永久化」+「2028 年规划 100% 兑现」+「9 倍 PE」**，三件事缺一件价格就落到 15 元以下。而外部数据显示**金峰值 2026-01-29（5,599）、铜峰值 2026-09-10（14,875）都已过去**，2026-11-25 金 3,591（距峰 −35.9%）、铜 11,880（−20.1%）——**"现货价永久化"这个假设正在被市场否定**，这才是股价从 43.45 跌到 22.97 的真实原因（而不是泛泛的"周期下行"）。规则：资源股必做「现价隐含的商品价格反解」，并把结果与「中周期均价」「压力档均价」并列成情景表 | `reports/182` §1.3、§3；证据 JSON `normalization.implied_assumption_of_current_price` |
| I-GROWTHDECOMP | **利润增长必须做「产量 × 价格 × 利润率」三因子分解**，否则无法判断是周期还是成长。紫金 2019→2025 归母 12.1 倍 = **产量 2.7 倍 × 价格 2.0 倍 × 利润率 2.2 倍**（产量年均 **+18pp**、价格 **+12pp**、利润率 **+14pp**）→ **产量是第一大驱动，用户的"成长性对冲周期"质疑在数据上成立**。但同一分解也给出前瞻：**2026 起利润率 38.44% 已是历史极值不能再扩、价格已从顶部回落，只剩产量一条腿（+12~15pp）**。规则：凡资源股/周期股，必须给这个三分分解 + 前瞻三因子的方向判断 | `reports/182` §2；证据 JSON `checks.growth_decomposition` |

## 39. 2026-11-26 研报接口 / 渠道复用神话 / 表态与数字背离（东鹏第二轮暴露；`reports/183`）

> 背景：用户要求把「库内没有的」补成「派 Agent 去库外抓」。紫金第二轮证明可行（`reports/182`）；东鹏第二轮进一步发现**一条比搜索引擎好用得多的抓取路径**，同时核验官抓到一条**7/7 全员犯的"表态与数字背离"**。

| # | 约束 | 依据 |
|---|---|---|
| I-REPORTSAPI | **抓券商研报全文的最优路径是东方财富研报接口，不是搜索引擎**（`web_search` 在本环境会返回 HTTP 401；搜狗/百度会跳验证码）。两步走：① 列表 `https://reportapi.eastmoney.com/report/list?code=<6位代码>&pageSize=40&beginTime=YYYY-MM-DD&endTime=YYYY-MM-DD&pageNo=1&qType=0`（返回 `data[]`，含 `title`/`orgSName`/`publishDate`/`infoCode`）；② 正文 `https://data.eastmoney.com/report/zw_stock.jshtml?infocode=<infoCode>`（HTML 内即含完整研报摘要与盈利预测表）。**优势：拿到原始研报而非二手转述、无需 API Key、单次可拿 40 份、涵盖分产品收入/分渠道/分战区/毛利率/费用率/一致预期前后值**。东鹏实测一次取回 2026-08-02 至 2026-11-06 共 11 份全文，把「市占率/竞争/渠道/出海/分红承诺」全部补齐 | `reports/183` §1.2、§7；`.planning/2026-11-26-eastroc-round2/grab_reports.py` |
| I-REUSEMYTH | **「渠道复用」能降低铺货成本，不能降低消费者的选择成本——必须用「单店单月动销」把它量化**。东鹏的估值叙事是「460 万终端无限复用 → 第二曲线自动孵化」，核验官把这句话换算成钱：**电解质 30.32 亿 ÷ 460 万终端 ÷ 9 个月 = 73.2 元/月/店 ≈ 18 瓶/月 ≈ 4.2 瓶/周**（能量饮料 308.7 元/月、茶 39.6 元/月、全品类 449.2 元/月）。**单店每周只卖 4 瓶意味着：单品动销越薄，对手一张「1 元乐享」券的替代杀伤是断崖式而非线性**。2026 仅新增 10 万终端（+2.2%）→ 铺货驱动已归零，增长只能靠 velocity，而 velocity 正是价格战的靶心。规则：凡「渠道复用/网络效应」类叙事，必须算出单店单月动销额与单周动销量，并与最低促销价对比 | `reports/183` §2.2；证据 JSON `checks.single_store_velocity` |
| I-TALKMISMATCH | ⚠️ **必须检查「表态」与「估值分子」是否背离**——这是 8 个 Agent 最容易集体犯的错。东鹏：**7/7 都在正文里说「PET 锁价红利不可持续」（5 人明确"一次性"），但 7/7 用的估值分子 51 亿对应 2027 净利率 21.26%（2026 为 21.56%，只低 0.3pp）——PET 一分钱都没回吐**。按他们自己的假设（−1.7~−2.3pp）2027 应为 45.5–46.9 亿，于是**所有买点表的「2027E PE」系统性低估 8–11%**（92 元的 13.2x 实际是 14.4x）。规则：凡报告里出现「某项红利不可持续」，必须在估值分子里把这项红利扣掉，并给出扣后的 PE；**表态与数字不一致时，以数字为准判定这份报告的立场** | `reports/183` §3；证据 JSON `checks.collective_blindspots` |
| I-CONSENSUSDRIFT | **集体把「预期下修」只传导到一半，等于悄悄扩张倍数**。东鹏：盈利一致预期砍 **15%**，而 8 位大师的买点只砍 **8.6%**（首档中位 99→90、S2 86.6→80、S3 77→70）——差额 = **把 2027E 倍数从 12.11/10.59/9.42x 抬到 12.96/11.52/10.08x（+0.85/+0.93/+0.66 turn），无人承认**。而且他们给的借口「80% 分红承诺值 0.85 个 turn」不成立：**payout 本来已是 84.1%，承诺没增加一分钱现金流**，且 80% 反而把 A 股股息率从 4.96% 压到 4.72%，核验官只给 0.1–0.6 turn。规则：下修买点时，必须同时报出「隐含倍数变了多少」；若倍数上升，必须显式论证为什么 | `reports/183` §5；证据 JSON `normalization.buy_zones` |
| I-ONEQUARTERYEAR | **压力测试不能只做一个季度，必须把一个季度的同比乘以四个季度**。东鹏：7 位大师里 **0 位**做过「2026Q4 继续 −8.6%」的算术——做完其实 FY26 只落在 **48.08 亿（±1%）**，2026 全年早已被一致预期定价，**全组对 2026E 下修的焦虑是错位的**。而**没人把一个季度的 −8.6%/18% 乘以一整年** → 2027 营收零增长 + 18% 净利率 = **40.37 亿（−20.8% vs 一致预期 51 亿）**，现价对应 **20.17x PE、A 股股息率仅 3.97%**，若给 12x 则 **66 元**。这条算出「国信的 43.9 亿不是最悲观尾部，40.4 亿比它还低 8%」，并直接定义了 S3=66 元。规则：单季异常必须做「年度化」与「持续四个季度」两套测算 | `reports/183` §3、§4；证据 JSON `normalization.downside_2027` |

## 40. 2026-11-26 PB/PE 分位背离 / 分红≈FCF / 折旧悬崖（福耀第二轮暴露；`reports/184`）

> 背景：福耀 `reports/169`（3 买 / 5 观察，A 股首档 47.4–49.5）时最大障碍是"汇兑看不懂所以不敢出价"。第二轮抓回 7 份研报把汇兑拆清，障碍消除，但暴露出四类新问题。

| # | 约束 | 依据 |
|---|---|---|
| I-PBPEDIVERGE | **PB 与 PE 分位背离时，先用 `PB = PE × ROE` 拆解，禁止单独用任一分位下结论**。福耀：`PB 3.885 = PE 17.63 × ROE 22.03%`。同一个 PB 3.885，在 2019 年 ROE 13.73% 下隐含 **28.3x**（贵得离谱），在期末 22.03% 下只是 **17.6x** —— **PB 的 10 年 66.9% 分位不是"贵"，是"市场已经把 ROE 从 14% 抬到 22% 这件事定价进去"**；**PE 的 5 年 19.7% 分位也不是"便宜"，是分母被 10.67 亿汇兑损失压低**。两个分位各自失真。规则：PB/PE 背离时，算"同一 PB 在不同 ROE 下的隐含 PE"，并把 ROE 是否处于历史峰值作为关键风险（福耀 ROE 22.03% 与净利率 20.34% 同为历史最高，含 3–4pp 周期） | `reports/184` §2.2；证据 JSON `checks.pb_pe_identity` |
| I-PAYOUTFCF | **股息率必须与「分红 ÷ FCF」对照，否则会把"分光现金流"当成"无风险收益率"**。福耀：DPS 2.20 × 26.097 亿股 = **57.4 亿**；2025 CFO 120.6 − 年化 capex 63.6 = **57.0 亿 FCF** → **分红 / FCF = 100.7%**，派息率 65–68%。所以 **H 股 4.74% 的股息率不是无风险收益率，它是把全部自由现金流分掉的收益率**，增长空间受 2027 年 capex 限制。规则：凡报股息率 >3.5%，必须同时给"分红 ÷ FCF"；>90% 就要标注"无再投资缓冲" | `reports/184` §3；证据 JSON `checks.payout_vs_fcf` |
| I-DEPRCLIFF | **重资产公司的产能扩张必须在估值里显式扣折旧悬崖，不能只算收入增量**。福耀：美国二期 + 安徽 400 万套 + 20 亿模具基地，**新增折旧 12/15/18 亿（15% 税盾后 10.2/12.75/15.3 亿）→ 2027 归母从一致预期 106.4 亿降到 96.2/93.65/91.1 亿，当前价对应 2027 PE 从 13.7x 升到 15.1–16.0x**。**2027 相对 FY26 只增长 +3.5% 到 +13.2%，不是市场预期的 +21% 到 +25%。** 而 6 位大师 **0/6** 量化过这一项。规则：凡在建产能占比 >15% 的制造业，必须给"新增折旧 → 归母 → PE"的三段敏感性表 | `reports/184` §4；证据 JSON `checks.depreciation_cliff` |
| I-FXSTRUCTURAL | **汇兑不能年年当"一次性"加回**。福耀：9M26 汇兑损失 10.67 亿 vs 上年同期收益 4.8 亿，**摆动 15.47 亿**；剔除后利润总额 +1.18%（未剔除 −16.93%）。这是"利润崩塌 vs 低速平台期"的判据分水岭。但**连续两年 15 亿级摆动意味着它是经常性负项**——若管理层实际不套保，正常化利润要再打折 3–5pp，不能每年全额加回（斯利普的"94 亿正常化"就等于把 10.67 亿全部加回，与李录的 88–93 亿不一致）。规则：报"剔除汇兑后"必须同时给"两年平均汇兑拖累后的结构性正常化"，并列出三个口径（报表口径 / Q4 零汇兑口径 / 结构性口径） | `reports/184` §2.1、§5 第 8 条；证据 JSON `checks.fx_bridge` |

## 41. 2026-11-26 三元 E 口径 / 诊断换了价格没换 / 要求回报率错位（美的第二轮暴露；`reports/185`）

> 背景：美的 `reports/171`（0 买/8 观察，买点 83）时理由「扣非 21.82x 太贵、经营在恶化」。第二轮抓回 9 份研报把 145.4 亿非经常性拆开，诊断全换，但 8 位大师的买点只挪了 1.8%。

| # | 约束 | 依据 |
|---|---|---|
| I-THREEE | **当"归母"与"扣非"指向相反方向时，必须给第三个数（还原口径），并承认这个数本身有误差带**。美的：归母 **474.6**（含长鑫 Q3 上市公允价值变动 58.1 亿 vs 上年 3.4 亿）、扣非 **329.2**（**剔掉了套保收益，却把被套保的汇兑损失留在成本里 —— 同一件事罚两次**：9M26 财务费用 41.28 亿 vs 上年净收益 67.49 亿，摆动 108.77 亿）、非经常性 **145.4 亿 = 归母 30.6%**。8 位大师还原中位 **377.5 亿，区间 346.8–415.0（极差 18.1%）**→ 真实 PE 17.3–20.7x。**关键：极差 18.1% 本身就是最重要的信息——真实利润的可还原程度是不确定的。** 规则：归母与扣非背离 >20% 时，禁止只用任一口径下结论，必须给三口径表 + 误差带 | `reports/185` §2.1；证据 JSON `checks.three_profit_definitions` |
| I-DIAGNOSISPRICE | ⚠️ **必须检查「诊断换了、价格没换」这个陷阱**。美的：第一轮锚是表观归母（15.14x），第二轮换成还原 E（19.03x）——**分母下修约 20%，而 8 家的买点只从 83 下修到 81.5（−1.8%）**。核验官原话：「**这不是重新定价，这是给旧价格换新理由。**」**根因：共识买点不是用盈利倍数算的，是用 7% 现金收益率算的**（共识首档 81.5 = 16.47x 还原 E / 7.17% 现金回报 / DDM 隐含 r 7.3%）；核验官要求 8% → **73 元**（16.00x / 8.01% / DDM r 8.0%）。**分歧不在盈利预测，在要求回报率：7% 还是 8%，差 10 元。** 规则：换锚之后必须重算买点并报出「分母变化 vs 买点变化」的比例；若分母降 20% 而买点只降 2%，必须在报告里显式解释差额从哪来 | `reports/185` §3；证据 JSON `normalization.methodology_flaw` |
| I-REQUIREDRETURN | **买点必须写明要求回报率，否则同一份盈利能推出差 10 元的价格**。美的实例：要求 7% → 81.5 元；要求 8% → 73 元；10 年 PE 中位 14.5x → 67.8–69.8 元；3 年 PE 中位 13.5x → 83.96 元；3 年 PB 中位 2.64 → 77.33 元。**五条独立路径落在 67.8–84，而现价 94.14 在区间之外。** 规则：每份报告的买入区都要标「本档对应要求回报率 X%、隐含 PE Y」。另注：**股息+回购的「综合股东回报」必须算实**——美的 4.57% + 1.64% = **6.21%**（不是卖方说的"接近 7%"），且 **分红+回购 / 归母 = 89%、/ FCF = 100.7%**，自由现金流已被分光 | `reports/185` §3、§4；证据 JSON `checks.buyback` |
| I-FVTPLTRAP | **长期战略持股若按 FVTPL 计量，它不是「一次性」而是「反复发生但非经营」**。美的持长鑫 4.5 亿股：8/8 方向正确地从正常化利润中剔除，但 **0/8 做 SOTP**（没把这 4.5 亿股按市值从 EV 里扣掉）、**仅 1/8 提示反转风险**。要害：**长鑫股价回撤 30% 会带来 −40 亿级单季归母，与经营毫无关系**。规则：凡「投资收益/公允价值变动」占归母 >20%，必须①做 SOTP 把持股按市值从 EV 扣除；②测持股下跌 30% 对归母的影响；③说明计量方式（FVTPL 还是权益法）与锁定期 | `reports/185` §4 第 1 条；证据 JSON `checks.collective_blindspots` |
| I-STALEPRICE | **A/H 溢价必须用同一时点的两边价格重算，禁止用滞后快照**。美的：库内 `ah_market_snapshot` 最后一行是 **2026-11-16**（A 90.55 / H 101.6 HKD → 溢价 4.12%），但 A 到 11-25 已涨到 94.14 → **实际溢价 8.24%**。**6 位大师沿用了 4.12%，只有段永平、李录自己算出 8.24%。** 规则：报 A/H 溢价必须写「A 用哪天的价、H 用哪天的价」；若 H 报价滞后 >5 个交易日，必须标注并按今日 A 重算一个「最新口径」 | `reports/185` §2.4；证据 JSON `checks.ah` |

## 42. 2026-11-26 风险地图装反 / 毛利归因 / 高派息下的 PB 公式（宇通第二轮暴露；`reports/186`）

> 背景：宇通 `reports/172`（1 买/7 观察，买点 24.25）时理由「国内需求塌 + 海外占比提升带动毛利率」。第二轮抓回 8 份研报，核验官发现这两条**方向都反了**。

| # | 约束 | 依据 |
|---|---|---|
| I-RISKMAP | ⚠️ **必须先算「各业务板块的利润占比」，再决定哪个是主风险——按收入占比判断会把风险地图装反**。宇通：8/8 把「国内 −15%」当主风险、把出口当"期权"，但核验官反推 9M26 拆分——**出口约 46% 收入但 63% 利润（净利率约 17%），国内约 54% 收入只 37% 利润（净利率约 8.5%）**；敏感性下出口仍占利润 53–72%。**出口 9M26 仅 +0.34%，是占比 63% 的利润主引擎在失速**。反算验证：「国内 −15%/年复合到 2028 年」只值 −8%（2028 归母 48.8 亿、EPS 2.20、现价 PE 14.5x）。规则：凡多分部公司，必须用「收入占比 × 分部净利率」反推利润占比，并用**利润占比**排序风险；出口/海外业务尤其要单独算利润率，不能用收入口径代替 | `reports/186` §3.1；证据 JSON `checks.export_vs_domestic_profit_split` |
| I-GROSSATTRIB | ⚠️ **毛利率提升必须逐项检查「贵的产品占比是否真的上升」——三类占比同时下降而毛利率上升，唯一解释是成本下降**。宇通 Q3：出口占总销量 38.6%→**36.3%（−2.3pp）**、新能源出口占出口 26.91%→**24.0%（−2.91pp）**、**单车营收仅 +0.41%**，而毛利率 **+2.75pp** → 唯一解释是**单车成本 −3.26%**（电池/钢材降价 + 采购降本）。8/8 却归因为"产品高端化 + 海外占比提升"。**叙事必须从"结构升级"改写为"成本通缩"，而成本通缩是最不耐久的**。附带一条更硬的：**毛利率 +2.75pp 但营收 −11.13% 把毛利额吃回去了——Q3 毛利额同比 −0.97%**，所以"扣非 +22.25%"不可能来自毛利（真正来源：减值冲回 +1.66 亿、税率下降 +1.14 亿）。规则：毛利率变动必须做「价 × 量 × 成本」三因子分解，并与「各产品占比」交叉验证 | `reports/186` §2.1、§3.2；证据 JSON `checks.volume_price_decomposition` |
| I-PBFORMULA | **高派息公司的 PB 公式必须用 `PB = ROE / r`（g=0），不能用 `(ROE−g)/(r−g)`**。宇通：派息率 99.6%、留存仅 20%，**g 在戈登模型里只能来自留存 → g≈0**；用 g=3% 的公式会把"合理 PB"**系统性抬高 24–28%**，导致 3 位大师的 PB 锚全部偏高。正确式：ROE 25%→PB 2.778（17.94 元）；ROE 15%→1.667（10.76 元）；ROE 38%→4.222（27.27 元）。另附一条：**对 99.6% 派息、净资产几乎不增长的公司，PB 没有均值回归机制**（Costco 常年 15 倍以上不是因为它贵，是因为它把钱分了）——**PB 高分位不是卖出信号，只意味着"不能用 PB 抄底"；真正的风险不是 PB 回归，是 E 回归**（E 一跌，PB 反而会涨） | `reports/186` §2.2；证据 JSON `checks.percentiles` |
| I-CFOANOMALY | **CFO 异常放大时必须问"是不是把未来的钱提前收了"，而不只是问"能否持续"**。宇通：**9M26 CFO − 归母 = +48.20 亿，而 FY2025 = −23.50 亿，一年摆动 71.7 亿**；D&A 与减值不足以解释，只能来自营运资本（合同负债/预收/收旧账）。**若为预收，则卖方 2027 年"+9% 到 +24%"的预测里有一块是借来的收入。** 8/8 只问"能否持续"（共识），0/8 问方向。规则：CFO/归母 >2 或同比 >200% 时，必须拆「营运资本释放 vs 真实经营改善」，并检查合同负债/预收账款同比；**且 CFO 锚必须用 2–3 年均值，禁用单季年化**（宇通 9M26 年化会给出 56–90 元的荒谬估值） | `reports/186` §3.3、§4；证据 JSON `checks.cash_flow_anomaly` |
| I-AGENTBOUNDARY | **子 Agent 会"越界取数"：数据包里没有的数字，它们会凭记忆补上**。宇通本轮 5 位引用了包内不存在的硬数字（capex 4.82 亿、员工 19,575、有息负债 2.92 亿、十年累计分红 232.5 亿、Van Hool 破产、研发费率 5.25%），而指令明令"不查库不爬网"。**最致命的是 capex**：它是 FCF 锚的唯一扣减项，缺失使 FCF 锚区间从 **14.1 元到 59.7 元（4.2 倍）**，锚等于没建。规则：① 报告必须标出"哪些关键输入是假设而非数据"；② 关键输入（capex、税率、少数股东权益）缺失时，**该锚作废，不要用"取个数"凑**；③ 事后审计要逐条核对"这个数字在数据包里吗" | `reports/186` §1.3、§5；证据 JSON `checks.collective_blindspots` 第 9 条 |

## 43. 2026-11-26 ROCE 分母灌水 / 拐点靠三连降定位 / 名义 DPS 假象（公牛第二轮暴露；`reports/187`）

> 背景：公牛 `reports/173`（2 买/6 观察，买点 34.0–38.0）时数据包把「ROCE 十年从 81.74% 降到 28.82%」和「PE/PB 双低分位」当成两个核心矛盾。核验官证明**两个都是假的**，并抓到 8/8 全员犯的时序错误。

| # | 约束 | 依据 |
|---|---|---|
| I-ROCECASH | ⚠️ **ROCE 长期下行时，第一步必须把净现金从 CE 里剔掉再判断——否则会把"现金堆积"误读成"资本回报衰退"**。公牛：报表 ROCE 从 81.74%（2016）降到 28.82%（2025），但 **CE 172.7 亿里 141.1 亿是净现金，经营性资本仅约 31.6 亿 → 经营 ROCE 是 151.5%（净现金口径）到 197.9%（现金类资产全剔口径）**。**报表 ROCE 下行 80% 以上是分母灌水。** 更要紧的时序：**2019→2020 一年就贡献了 52.9pp 下行里的 24pp**（CE +67.6%、EBIT 仅 +1.5% → 60.39%→36.35%），那是 IPO 现金进账，不是生意变差；**2020→2025 CE +84.3% vs EBIT +76.8%，几乎同步**。真正判据是**增量 ROCE：(48.1−26.8)/(172.7−55.9) = 18.2%**，仍显著高于资本成本。规则：ROCE 下行必须做三步——① 剔净现金重算；② 找出下行发生在哪一年（IPO/增发年要单独标）；③ 算增量 ROCE | `reports/187` §2；证据 JSON `checks.falsified_core_conflict_1_roce` |
| I-INFLECTION | **"拐点"不能看单季，要看三连降（营收/毛利额/扣非/毛利率四条线同时）**。公牛：8/8 都认定 2026Q3 是拐点，但真断点在 **Q2**——扣非同比 **Q1 +15.09% → Q2 −7.2% → Q3 −25.03%**；毛利额同比 **Q1 +8.51% → Q2 −4.4% → Q3 −10.36%**；毛利率 **42.74% → 40.75% → 39.48%**。**Q2 的毛利率跌幅（−2.76pp）比 Q3（−2.20pp）更大**，Q2 扣非已先转负。规则：判断拐点必须列**至少 3 个季度 × 至少 3 个指标**的同比序列；单季大跌只是"加速"，不是"拐点" | `reports/187` §4.1；证据 JSON `checks.real_inflection_point` |
| I-COSTTIMING | ⚠️ **成本类归因必须用"早期季度是否也体现"来验伪**。公牛：卖方与 7/8 大师都说 Q3 毛利率下滑是"铜铝塑料粒子高位"，但 **2026Q1 毛利率同比还是 +1.70pp**（Q1 铜铝同样在高位）→ **若是原材料主因，Q1 就该开始体现**。更自洽的解释是 **Q2 起需求转弱 → 渠道补贴/降价/结构下移**。这条错误的代价极大：它让 7/8 推断"成本回落即修复"，把周期性误当可自行修复的成本问题。规则：凡"原材料/汇率/运费"类归因，必须检查**该因素在高位时的更早季度是否也出现过**；出现过而业绩没坏，则该归因不成立 | `reports/187` §4.2；证据 JSON `checks.raw_material_attribution_mismatch` |
| I-NOMINALDPS | ⚠️ **DPS 跨年比必须先做转增/送股复权，否则会得出完全相反的结论**。公牛：名义 DPS 从 3.30（2023）→ 3.10 → 2.40 → 1.90，表面"砍分红 42%"；但**三年三次转增，股本 6.01→8.90→12.93→18.09 亿（3.0 倍）**，复权到今日股本后是 **1.10→1.53→1.71→1.90（逐年上升 +73%）**，分红总额 **19.8（FY22）→34.4 亿（FY25）**。**公司不是砍分红，是在连续提高派息率。** 规则：凡 DPS 序列下降，先查 `dividends.transfer_share` 与 `stock_dividend`；有转增就复权后再比，或直接用"分红总额 ÷ 归母"看 payout 趋势 | `reports/187` §5 第 1 条；证据 JSON `checks.dps_illusion` |
| I-INTINCOME | **剔现金做估值时，分子（E）也要剔利息收入**。公牛：现金类资产 148.4 亿，按 1.8–2.2% 计**年利息约 2.7–3.3 亿**，含在 TTM 归母 39.23 与扣非 34.67 之内（非经常性 4.56 亿的大头）→ **剔利息后核心经营利润 ≈ 34.67 − 3.1 = 31.6 亿**。若不剔，等于用"含利息的 E"去除"剔现金的 EV"，双重高估。规则：净现金占市值 >10% 时，必须同时给"剔现金 PE"与"剔现金且剔利息的核心 EV/核心经营利润" | `reports/187` §5 第 2 条；证据 JSON `checks.interest_income_in_profit` |
| I-VERDICTLAG | **判决标签必须跟随自建估值更新**。公牛：8 位自建 IV 均值 **36.11 元**，现价高 **11.6%**；**7/8 的 IV 上沿低于现价**（仅 1 例例外），按自己的模型股票已高估 3%–29%，**却无人给"回避"**。且 **6/8 的首档仍落在第一轮 34.0–38.0 区间内**（只跌出 1–2 元），"下修"全部体现在二三档——而二三档需要财报验证才触发，**事实上等于把决策推迟到明年 4 月**。规则：报告收尾必须做"**IV 与现价对比 × 判决标签**"的一致性检查；若 IV 上沿 < 现价而标签是"观察"，必须解释为什么不写"回避" | `reports/187` §5 第 4、5 条；证据 JSON `checks/verdict_label_lag` |

## 44. 2026-11-26 少数股东权益入 EV / 跨财年 DPS 错位 / 分红口径三分（神华第二轮暴露；`reports/188`）

> 背景：神华是 13 家里唯一"真贵"的一家（PB 三个窗口全 100% 分位、距 52 周高 −0.3%），但数据包本身在两处犯了错，核验官与主控复算纠正。

| # | 约束 | 依据 |
|---|---|---|
| I-MINORITYEV | ⚠️ **净负债公司 + 少数股东权益巨大时，EV 必须双加，否则会低估 2 个 turn**。神华：**净负债 296.8 亿（不是净现金）+ 少数股东权益 969.2 亿** → 严格 EV = 11,239 + 296.8 + **969.2 = 12,505 亿** → **EV/TTM 归母 21.49x、EV/TTM 扣非 23.73x**（而市值口径只有 19.31x）。规则：算 EV 时 `EV = 市值 + 有息负债 − 现金 + 少数股东权益`；**少数股东权益占净资产 >20% 时必须加进 EV**，否则等于把不属于母公司股东的资产算成母公司的。配套：还须检查「归母 / 合并净利」比例，神华 TTM 归母 582.0 亿而少数股东权益 969.2 亿，说明并表体量远大于归母 | `reports/188` §2.1；证据 JSON `checks.valuation_extremes.three_rulers.strict_ev` |
| I-DPSFISCAL | ⚠️ **DPS 的「支付日 TTM」与「财年归属」是两个口径，跨年比较前必须归位**。神华数据包写"DPS 从 3.24 降到 2.01，砍 38%"，但 3.24 = **0.98（2025-11-10，FY2025 中期）+ 2.26（2025-07-07，FY2024 末期）—— 跨两个财年**；按财年归属 **FY2024 = 2.26 → FY2025 = 0.98 + 1.03 = 2.01，真实 −11.1%**，派息率从 126% 回到 82.5%（解释了 34 个点），EPS 下降只解释 5 个点。**结论完全反转：不是"砍分红 38%"，是"派息率从不可持续的 126% 正常化"。** 规则：`dividends` 表按 `ex_date` 取 TTM 会混两个财年；报 DPS 同比必须写「按财年归属」，并同时给派息率 | `reports/188` §3；证据 JSON `checks.dps_optical_illusion` |
| I-AHDIVTRAP | **A/H 折价不能用股息差来解释，要算"靠股息差追平折价需多少年"**。神华：H 税后股息 4.34% vs A 后税后 4.02%，**只多 32bp**；而 A/H 溢价 **35.09%** → **靠股息差追平需要 94 年（32bp 口径）/ 66 年（现价 +46bp 口径）**。所以「H 股息高所以买 H」是错的理由——**股息税一动理由就崩**。H 真正值钱的是**资本折价**：同样的 DPS 2.01，H 花 37 元买、A 花 52 元买，**分红一样多、本金少三成**，而资本利得目前不征税。规则：凡 A/H 折价 >20%，必须算「股息差追平年数」；若 >20 年，则买 H 的理由必须改写为"资本折价"而非"股息优势" | `reports/188` §2.4；证据 JSON `checks.ah_test` |
| I-LTCONTRACT | **长协/长约比例下降是稳定性溢价的减项，不是中性项**。神华 **Q3 电煤中长协占自产煤 79.29%，而 2026H1 是 84.69%（−5.4pp）**；开源下调 2026–28 年盈利的原话就是「公司长协占比高，**吨价涨幅不及预期**」。**长协既是保护也是封顶**：上行时涨不动（吨价只 +3.1% 而市场煤 +13.5% 的外购煤才能涨），下行时不会全跌。规则：报"高长协 = 稳定"时必须同时给"上行时的机会成本"，并跟踪占比变化方向 | `reports/188` §2.2；证据 JSON `checks.volume_quality` |
| I-PROCESSFIX | ⚠️ **核验官 Agent 的结构化返回连续两轮失败（公牛 187、神华 188），且本轮还缺了 1 份大师（芒格）**。已确认不是内容缺失（`audit.md` 与 masters 文件都完整落盘），而是 schema 校验失败。**处置规则：① 报告必须如实记录"返回 null 但文件已落盘"；② 主控必须独立复算关键算式并在报告里列出复算清单；③ 下一轮起，核验官的任务书里减少必填字段数量、把复杂数组改为字符串，降低校验失败率；④ 派核验官前先核对大师份数**。神华本轮主控复算 8 个算式全部通过（增量 ROCE、压力测试吨毛利、煤电对冲净额、严格 EV、EV/归母、EV/扣非、A/H 股息差年数、DPS 财年口径） | `reports/188` §8；证据 JSON `checks.process_incidents` |

## 45. 2026-11-26 破净恒等式 / 增量毛利率 / 压力测试缺失（大秦第二轮暴露；`reports/189`）

> 背景：大秦 `reports/175`（2 买、6 观察，买点 3.42–4.05）把 PB 0.593（全史 2.0% 分位）当安全边际。第二轮 8 位大师**全部识破这一点**（13 家里第一次出现这种强共识），判决变成 0 买、6 观察、2 不买。

| # | 约束 | 依据 |
|---|---|---|
| I-PBIDENTITY | ⚠️ **破净（PB<1）绝不可直接当安全边际，必须先做恒等式检查**：`PB = PE × ROE`。大秦：`0.593 = 17.75 × 3.34%`（分毫吻合）——**0.593 不是"资产打四折"，是"资产回报率打三折"被市场正确翻译成价格**。ROE 从 2018 年约 11% 崩到 3.34%。**戈登反推证明市场已预付修复**：按 7.5%–8% 股权成本、2% 永续增长，0.593 的 PB 隐含可持续 ROE 约 5.0%–5.6%（是当下 3.34% 的 1.6–1.7 倍）；若 ROE 停在 3%–4%，合理 PB 只有 0.22–0.42。规则：凡 PB<1，必须算 ①`PB = PE × ROE` ②戈登反推的隐含 ROE ③资产能否变现（大秦 1,646 亿净资产主体是钢轨路基隧道，**不能清算、不能转产、不能自主提价**——运价受发改委管制） | `reports/189` §2.1；证据 JSON `checks.pb_illusion` |
| I-INCRGM | ⚠️ **"运量增长"必须换算成"增量毛利率"，否则会把价值毁灭当成需求健康**。大秦 2026H1：营收 +23.2 亿（+6.2%）、两端物流辅助费 +12.91 亿（9.07→21.98，+142.43%）、**毛利额反而从 52.1 降到 51.2 亿（−0.9 亿）→ 增量毛利率约 −4%**。**"多拉 2.5% 的货、多收 23 亿，毛利还少了近 1 亿"——剔除 12.91 亿让利，毛利本该 +12 亿，实际倒贴 0.9 亿。** 这不是"先投入后收获"的曲线，是"用毛利买运量"的直线。配套判据：**量增的同时 9 月运量 −0.15% 年内首次转负**（量增先熄火，费用留在成本表里）。规则：凡"以量补价/让利引流/规模效应"类叙事，必须算 `Δ毛利 ÷ Δ营收` = 增量毛利率；为负即判价值毁灭 | `reports/189` §2.2；证据 JSON `checks.volume_vs_profit` |
| I-STRESSTEST | ⚠️ **凡估值依赖"利润率修复"的公司，必须做「量再降 X%」的量化压力测试**。大秦：**8/8 大师都没做这道题**（只有马克斯给了 −3% 至 −5% 的定性情景，不是 −10% 的量化）。核验官算了：TTM 营收 788.2 → 运量 −10% 后 709.4 亿、毛利率再降 2pp 到 5.08% → 毛利 −19.8 亿 → 税后 −14.8 亿 → 扣少数股东漏出 −12.7 亿 → **归母 55.0 → 42.3 亿**；若两端物流费用刚性维持 43.96 亿（H1 年化）→ **39–41 亿**；若朔黄也降 10% → **36–38 亿**。**对应 PE 23–27x。** 规则：压力测试必须给「归母 → PE → 股息覆盖率」三连锁，不能只说"会更糟" | `reports/189` §3；证据 JSON `checks.stress_test` |
| I-TRAILINGFEE | **一次性费用 vs 结构性费用，必须用「占营收比重」而非「同比增速」来判断，并给出期限与判据**。大秦两端物流辅助费 H1 年化 43.96 亿 = **TTM 营收的 5.58%**；在当前 776 亿营收、8.62% 毛利率的结构下，**要回到 20% 毛利率，其他成本必须再压约 88 亿，或运价必须大幅上调**。规则：设四条判据 + 明确期限（大秦定在 **2027 年中报 2027-08-31**）：① 费用占营收比重见顶回落；② 分部毛利率回到目标线并连续两季；③ 新业务毛利率转正 ≥3%；④ 量增与毛利率同向。届时无一成立即判结构性、长期盈利假设一次性下修 | `reports/189` §2.2；证据 JSON `checks.volume_vs_profit.four_tests_deadline_2027_h1` |
| I-CONSENSUSCHK | **一致预期必须先跟已实现的前三季对账**。大秦：2026E 一致预期 59.7 亿，而前三季已实现 58.24 亿 → **Q4 必须 +1.46 亿**，但 2025Q4 是 **−3.24 亿**、毛利率 −4.68%。**按 Q4 继续亏损推算，2026 全年更可能只有 55 亿，2026E EPS 0.302 至少高 7%–8%，对应 PE 不是 16.4 倍而是约 17.8 倍。** 规则：凡用一致预期，先做 `已实现 YTD + 去年同期 Q4` 的下限校验；差额 >5% 即标"预期偏高"并给修正值 | `reports/189` §5；证据 JSON `checks.data_contradictions_found` |

## 46. 2026-11-26 特许权续期开关 / DCF 网格冒充区间 / 建造收入不虚增利润（宁沪第二轮暴露；`reports/190`）

> 背景：宁沪 `reports/176`（2 买、5 观察、1 不买，买点 9.49–11.85）同时给出"有限期 DCF 内在价值 2.78–8.27 元"——**买点上沿 11.85 比它自己的估值上沿 8.27 还高 43%**。本轮核验官把第一轮的公式反推出来，证明那不是一个价值区间。

| # | 约束 | 依据 |
|---|---|---|
| I-CONCESSION | ⚠️ **特许经营权类资产（高速公路、水务、燃气、机场）的估值，第一位变量是"到期后能否续期"，不是财务预测**。宁沪：**改扩建是否法定触发收费期限重新核定**这一条**值 2.3 倍估值**——**不能续期（加权剩余 12 年、8% 折现、终值严格 0）→ 6.90 元**（A 14.41 高 109%、H 9.49 高 38%）；**能滚动续期 25–30 年（资产变准永续，合理 PE = 1/(8%−2%) = 16.7x）→ 15.98 元**（A 反而"合理偏低"）。**中间没有任何财务变量能移动这么大的幅度。** 配套反解：要让 14.41 在 8% 下成立，FCFE 必须做到 84.8 亿（+84%），或年限拉到约 50 年，或按永续 6.35% 要求回报——三条都没证据。规则：凡特许权类资产，**先查剩余年限与续期条款，拿不到就把买点作废**（宁沪把"逐路到期表 + 加权剩余 ≥15 年"列为 T1 的硬门槛） | `reports/190` §3；证据 JSON `checks.the_key_variable` |
| I-DCFGRID | ⚠️ **"内在价值区间"必须检查它是不是一个多参数网格的对角线两端**。宁沪第一轮：`FCFF 60.7 × 年金系数 − 净负债 304.3，× 75.75% 权益比例` → **15 年**×9% = 2.78、**22 年**×7% = 5.52、**32 年**×6% = 8.28 —— **2.78 与 8.27 只是"最短年限×最高折现"与"最长年限×最低折现"两个极端，5.52 才是基准**。而且它**双重扣减**：净负债在 FCFF 里扣过利息、又从 EV 里扣一次；再乘 75.75% 把少数股东权益也打两次。规则：报 DCF 区间时，必须写清"区间是由哪两个参数同时取极值产生的"，并给出**单参数敏感性表**（固定其他参数、只动年限）；若区间宽到 3 倍，必须指出它是"假设宽度"而非"价值不确定性" | `reports/190` §2.1；证据 JSON `checks.round1_dcf_debunked` |
| I-CONSTRUCTPROFIT | ⚠️ **"建造期收入"虚增的是营收，不是利润——绝不能从归母里再扣一次**。宁沪 2026H1 建造期收入占 **35.33%**（2025 约 **40.2%**，注意研报的 21.25% 是"其他非通行费收入占剔除建造后营收"，**口径不同**）；但**建造收入与建造成本大致对冲、毛利接近零、不进归母** → **PE 15.75 的分母 46.1 亿本来就是干净的**。若硬按 2% 净利率算，2025 年 81.6 亿建造收入对应税后 1.2 亿、PE 从 15.75 升到 16.17，**影响仅 +2.7%，可忽略**。**该还原的是收入口径**（2025 真实营收 159.9 亿、真实毛利率 38.2%、净利率 28.8%）与 **P/S 和 EV/S**，不是 PE。**它的真实含义是：35%–40% 的建造收入意味着更多资本开支、更多债务、更多未来折旧——它是"投入"不是"利润"，所以不能给更高 PE** | `reports/190` §2.3；证据 JSON `checks.construction_revenue` |
| I-LAYERCONFUSION | ⚠️ **"本轮集体上修/下修"必须分清是相对哪一层**。宁沪：第一轮有**两层估值**——主控 DCF 2.78–8.27（基准 5.52）与**八位大师自己的 IV 8.9–12.0（中位 10.6）**；**大师共识本来就在主控 DCF 上沿之上**。本轮大师给 8.1–10.0（中位 9.70），相对主控层是上修、**相对他们自己第一轮却是下修 11.7%**。**"本轮集体上修内在价值"是错觉**。规则：跨轮对比必须写"相对哪一层的哪一轮"，两个方向相反的变化不能混成一句"上修" | `reports/190` §2.1；证据 JSON `checks.round1_dcf_debunked.layer_confusion` |
| I-LABELINFLATE | **判决标签必须与实际买点距离交叉校验，否则"观察等待"会变成礼貌的"不买"**。宁沪：7 份贴"观察等待"，但其中 **5 份首档价距现价 −39% 至 −48%**（李录 −48.4%、格林布拉特 −45.9%、马克斯 −40.3%、巴菲特 −39.6%、费雪 −38.9%）——**标签实际含义已是"不买，除非崩盘"，与"不买"无操作区别**。配套另一个老毛病本轮仍未修净：**仍有 3 处"买点高于自己 IV"**（芒格 T1 9.50 对 IV 10.0 只有 −5%、格林布拉特 7.80 对 8.1 只有 −3.7%、斯利普的 A 等值 10.06 甚至写在 IV 10.0 之上）。规则：报告收尾必须做"**首档距现价 % × 判决标签 × 首档 vs 自建 IV**"三列校验表 | `reports/190` §5；证据 JSON `checks.label_inflation` |
| I-AHONLY | **"只能买 A"的结论不该是"等一个永远等不到的价格"，而应直接说"这单不做"**。宁沪：A 14.41 要跌 45.9% 到 T1，而同一时间 H 只需跌 17.9% 到等值；**若 A 真跌到 7.80 而 H 不动，A 反而比 H 便宜 17.8%——说明这个价位只可能来自 A 股流动性事件，不可能来自基本面**。规则：A/H 溢价 >40% 时，A-only 投资者的正确表述是"**要么等溢价收敛到 20% 内（此时 A 仍需低于合理价值），要么不做**"；**不要给出一个只在极端事件下才触发的等待价**，那会诱导投资者无限期空等 | `reports/190` §2.2；证据 JSON `checks.ah_reality` |

## 47. 2026-11-26 清算价值的两个重复 / 一致预期环比校验 / 现金不是可分配（海螺第二轮暴露；`reports/191`）

> 背景：海螺 `reports/177`（2 买、6 观察，买点 13.00–14.80）建立在"2025 年 81.1 亿是周期底"+"清算价值 16.35 元"两个前提上。第二轮 Q3 扣非只剩 **1.06 亿**，两个前提同时被打穿。

| # | 约束 | 依据 |
|---|---|---|
| I-LIQDOUBLE | ⚠️ **算清算价值时有两个几乎必犯的重复扣加**：① **归母权益（BPS × 股本）本身已经扣过少数股东权益，不能再减一次**；② **净现金已包含在权益里，不能再加回一次**。海螺第一轮两处都犯了：`BPS 35.95 × 52.771 = 1,897.1 亿归母权益`里再减 106.6 亿少数股东权益、再加回 170.2 亿净现金。正确做法是**从资产端打回收率**：现金 × 95% + 营运资产 × 70% + 固定/在建 × 45% + 无形商誉 × 50% + 其他长期 × 40–50% − **总负债** − **少数股东清算索偿** = 归母清算价值。海螺重算结果：**756–824 亿 = 14.3–15.6 元（中枢 15.0）；压力 600–650 亿 = 11.4–12.3 元**（原 16.35 元） | `reports/191` §2.3；证据 JSON `checks.liquidation_correction` |
| I-CONSENSUSQOQ | ⚠️ **一致预期必须做"隐含 Q4"的环比可行性检验，而不只是 YTD 缺口**。海螺：**2026 前三季归母 27.43 亿、Q3 单季 2.16 亿（扣非 1.06 亿）**，而 2026E 一致 41.1 亿 → **隐含 Q4 需 13.67 亿，环比 Q3 增长 533%**。同期行业还在恶化（产量 −8.6%、均价 −7.8%、煤价 +30.6%）。→ **一致预期不成立，2026 真实归母更接近 30–35 亿。** 规则：算完"YTD 缺口"后，还要算"这个缺口 ÷ Q3 单季 = 几倍"，**>2 倍即标"预期不可达"**；并检查行业量价方向是否支持环比改善 | `reports/191` §0、§2.2；证据 JSON `checks.the_key_data` |
| I-CASHNOTDIST | ⚠️ **"账上现金"≠"可分配现金"，三个折扣必须同时打**：① **净现金 vs 总现金**（海螺 425 亿现金里只有 **170.2 亿是净现金**，占市值 17.9%）；② **少数股东对应的部分不归母**（106.6 亿少数股东权益）；③ **受限资金与理财折价**（结构性存款、保证金、子公司层面锁定）。**配套的正确估值方式是"扣净现金后的主业 PE"**：海螺 949 − 170.2 = **778.6 亿** → ÷TTM 归母 45.5 = **17.1x**、÷2026E 41.1 = **18.9x**、÷TTM 扣非 36.0 = **21.6x**、÷Q3 年化 8.6 = **>100x**。规则：净现金占市值 >10% 时，必须给"扣净现金主业 PE"，否则会把"账上有钱"误当"估值便宜" | `reports/191` §2.1；证据 JSON `checks.pb_trap_consensus` |
| I-MECHANICALMEAN | **跨周期均值不能直接乘 PE——它会产出荒谬的价格**。海螺：**十一年均值 189.8 亿 × 10–18x = 36–65 元；峰值期（2018–2021）均值 329.6 亿 × 10–18x = 62–112 元**，而现价 17.98。原因是那些年份是"地产上行 + 供给侧改革 + 价格协同"三重叠加的**非经常状态**。**只有谷底口径可用**：TTM 45.5、2026E 41.1、2024–2026 谷底均值 66.4。规则：做正常化盈利时，**必须同时给"峰值期均值"与"谷底期均值"两套结果并说明为何弃用峰值**；若峰值口径算出的价格 > 现价 3 倍，即为该均值失效的明确信号 | `reports/191` §3.1；证据 JSON `normalization.anchor_1_normalized_earnings` |
| I-PROFITNOTCASH | **周期性行业"高股息"必须用派息率与 CFO 双检，不能用股息率倒推价值**。海螺：TTM DPS 0.74 ÷ EPS 0.8625 = **派息率 85.8%**（已无缓冲垫），且 DPS 从 2023 年 1.48 → 2024 年 0.96 → 2025 年 0.95 → TTM 0.74（**连续三年下降**）。**若 2026 年 EPS 降到 0.65–0.70，5% 股息率的可持续性不足。** 卖方一边把 2026–28 EPS 砍 31%/29%/24%，一边用"2026 年股息率约 5%"说便宜——**这是用历史分位代替估值的典型**。规则：周期股报股息率必须同时给 ①派息率 ②CFO/分红覆盖倍数 ③DPS 三年趋势 | `reports/191` §3.1、§0；证据 JSON `checks.dividend_sustainability`、`checks.sellside_cuts` |
| I-AHTAXPARITY | **A/H 折价必须做"税后股息平价"检验，不能只看毛股息**。海螺：A/H 溢价 **22.52%**（H 便宜 18.4%），H 毛股息 5.08% > A 4.15%，**但港股通 20% 红利税后 H 只有 4.06% < A 的 4.15%**。→ **20% 税率下 H 要便宜约 25% 才能与 A 税后持平。** 规则：报"A 贵 / H 便宜"时，必须同时给四个数：A 毛 / A 税后 / H 毛 / H 税后（按适用税率）；若 H 税后不占优，则"A/H 折价"只能作为**资本利得**理由（且需说明 A/H 折价的历史收敛概率），不能作为股息理由 | `reports/191` §2.4；证据 JSON `checks.ah_test` |

## 48. 2026-11-26 分红分母是 CFO / 三锚同源假收敛 / 年限价签（中国国贸第二轮；`reports/192`）

> 背景：国贸 `reports/178`（2 买、6 观察，买点 18.30/17.50/16.69）把"营收跌、利润涨"当利好。第二轮发现 **DPS 与 CFO 两年同步 −17.7%，而归母只 −4.8%**——分红的分母不是 EPS。

| # | 约束 | 依据 |
|---|---|---|
| I-DIVDENOM | ⚠️ **收租型/重资产公司的分红，必须用 CFO（或 FFO）而不是 EPS 做可持续性校验**。国贸：**DPS 1.30 → 1.10 → 1.07（−17.7%），CFO 19.2 → 18.0 → 15.8（−17.7%），两者完全同步；而归母只从 12.6 掉到 12.0（−4.8%）**。缺口正好等于"利息收入 + 费用压降 + 酒店毛利修复"这三项**不消耗现金**的改善之和。**利润表在变好看，现金流量表在变难看，而分红跟着现金流量表走** —— 这是收租型资产最经典的晚期信号（折旧到期、租金重定价、资本开支延迟三项同时出现时，利润总是最后一个掉下来的）。配套：按 CFO −9.5%/年外推，分红覆盖 2027 年 1.20x、2028 年 1.09x、**2029 年 0.98x 必须降息** → 可持续窗口 2–3 年。规则：报股息率必须给"**TTM DPS / 前瞻 DPS（派息率 × 一致 EPS 或正常化 EPS）/ CFO 覆盖倍数**"三个数；国贸真实前瞻股息率是 **4.39%–4.71%，不是 4.94%** | `reports/192` §0、§3；证据 JSON `checks.the_key_data` |
| I-ANCHORIDENTITY | ⚠️ **多锚"互相验证"可能是同一个锚被数了两遍**。国贸：盈利锚 `16 × 1.082 = 17.31`、股息锚 `5.5% × 0.952 = 17.31` —— **这两个在代数上必然相等**，因为 `PE = 派息率 ÷ 要求股息率 = 0.88 ÷ 0.055 = 16.0`。所谓"盈利锚与股息锚收敛"没有任何独立信息量。规则：报三锚时必须写出 `PE = payout / 要求股息率` 这个恒等式，并说明**哪两个锚在代数上不独立**；真正独立的只有"分母（正常化 E）"和"折现率"两个自由参数 | `reports/192` §4.2；证据 JSON `normalization.three_anchors_identity` |
| I-YEARPRICETAG | ⚠️ **有限期资产的三档买点不应是"三个折扣价"，而应是"三张到期后资产不值钱的年限价签"**。国贸核验官做法：A 15.00 = **20 年零终值 15.20**；B 13.60 = **15 年零终值 13.66**；C 12.20 = **12 年零终值 12.41**（C 档无条件执行，因为 12.20 < 12.41，"即使只剩 12 年也不亏"）。**这样每一档都不依赖任何乐观假设，且把"不知道年限"这个不确定性直接编码进价格阶梯。** 配套决策树：地权未披露 → 只挂 C 档 3%；披露 ≥30 年且续期可控 → 三档上移 20%、总仓 10%；披露 <15 年且补缴大额 → 全档作废重估 | `reports/192` §4.3；证据 JSON `normalization.buy_zones`、`decision_tree` |
| I-LANDBASECASE | ⚠️ **"最坏年限"必须设为基情景去算一遍，不能只当尾部**。国贸：**1994–1997 年拿地 + 商业用地 40 年 = 2034–2037 到期 → 剩余 8–11 年**，按 8%、零终值对应 **10.2–11.9 元/股，现价 21.68 高估 45%–53%**。8 位大师里有 6 位给了"≤15 年"情景，**但全部当尾部而不是可能的基情景**。若 8–14 年是基情景，"观察等待"不变，但**中枢从 18 元掉到 12–13 元，三档买点全部作废重挂**。规则：凡有限期资产，必须把"法定年限 − 拿地年份 = 最坏剩余"单列一行，并检查它与当前定价的差距 | `reports/192` §2.3；证据 JSON `checks.land_lease` |
| I-CALIBERMIX | **"利息收入贡献多少"必须分三个口径，混用会得出方向相反的结论**。国贸：① **水平口径**（当下每年都有）3.9%–5.8%；② **TTM 同比增量口径**（解释同比变化该用这个）**0.6%–1.5%**；③ **较历史存量改善口径** 6.7%–8.1%。八份 2.2%–10% 的分歧 **100% 来自选错口径**。→ **由此直接推翻芒格的一个结论**：他说"剔掉利息后利润其实在跌（−2.5%～−3.8%）"，但按同比口径只该扣 0.08–0.19 亿，**可比归母应为 +2.1%～+3.0%，方向错、幅度差 5–7pp**。规则：凡"剔除某项后利润如何"的判断，必须写明**剔除的是哪一年基准的该项** | `reports/192` §2.4；证据 JSON `checks.interest_three_calibers` |
| I-MASKAHEAD | **"多个假设叠加"往往是同一个量的不同写法；"一次性改善"常被漏掉**。国贸本轮两例：① **"出租率 90→85% + 租金 −10%" 恰好等于收入 −15.0%**（90%→85% 是相对 −5.56%，乘租金 −10% 正好 −15.0%）——**三个假设是同一件事的三种写法，不是三重打击**；② **唯一的真实经营改善是酒店毛利率 2.1%→7.1%（+5.0pp），年化 0.24 亿 = TTM 归母增量的 53%/40%，8/8 全部漏掉**。配套：**纪律强度要与伤害量级匹配** —— 5 位把"出租率破 85–88%"写成"清仓"，而 85% 只对应归母 −8%～−12%、每股价值 −6%～−9%，**用 6–9% 的估值伤害触发清仓，说明卖出条款是从模板抄的** | `reports/192` §3；证据 JSON `checks.two_severe_collective_errors`、`other_findings` |
| I-AGENTHANDOFF | ⚠️ **主控向核验官传递大师结论时必须核对份数（磁盘 .md 数 == 传入条数）**。国贸本轮主控只传了 5 份而磁盘有 8 个 .md，**缺芒格、马克斯、斯利普**；神华那轮同样丢了 `munger.md`。核验官自己读盘补齐并指出："否则每轮『份数核验』都在核验一个残缺样本。" 而被丢的这三位恰好质量最高（芒格唯一把利息口径算到 6–8%、马克斯唯一做了概率赔率、斯利普唯一把问题重构为"能不能续期"）。**另附一条反向教训：核验官也会误判 —— 它称"PB 与净资产打架 3.5%"，实为拿 6 月末的 93 亿比 9 月末的 96.37 亿，差额 3.34 亿恰等于 Q3 单季归母**；主控必须复算核验官的关键指控 | `reports/192` §7；证据 JSON `checks.process_defect`、`other_findings.auditor_own_error_corrected` |

## 49. 2026-11-26 峰值在Q2不在Q3 / 税前ROCE比税后WACC / 票数变了价格没变（海康第二轮；`reports/193`）

> 背景：海康 `reports/179` 是 13 家里唯一 5 买/3 观察/0 不买（首档中位 30.50）。第二轮判决变成 2 买/6 观察，**而首档中位仍是 30.50**。

| # | 约束 | 依据 |
|---|---|---|
| I-PEAKQUARTER | ⚠️ **"连续 N 季上行"必须检查最后一格的方向——峰值可能不在最新季**。海康数据包称"毛利率连续八个季度上行"，但序列是 **42.16 → 44.92 → 45.41 → 45.67 → 47.13 → 49.09 → 50.67 → 49.05**，**峰值在 26Q2（50.67%），26Q3 环比 −1.62pp**；同比扩张也从 +5.26pp 收窄到 +3.38pp。**而这时存货刚好同比 +65.8%、达 333.34 亿。** 一个被用来证明"毛利率中枢上移"的序列，在最新一格已经转向。规则：报"连续 N 季改善"必须①给出完整序列②标出峰值位置③给出最后一格的环比与同比变化方向；**若最后一格反向，"连续改善"应改写为"N 季改善已于最近一季终止"** | `reports/193` §0、§3；证据 JSON `checks.the_key_data` |
| I-TAXMISMATCH | ⚠️ **ROCE/ROIC 是税前口径（EBIT/CE），不能直接与税后 WACC 比较**。海康：2016→2025 增量 ROCE **12.97%（税前）** → **按 25% 税只有 9.73%**，仅比 9.0% WACC 高 **0.73pp**；按 15% 高新税率 11.03%。**8 份里多数直接把 13.0% 与 8%–9% WACC 对照，普遍高估了安全边际。** 规则：报增量 ROCE 必须同时给**税前与税后两个数**，并写明 WACC 是税前还是税后；若税后增量 ROIC < 要求回报，"明显高于资本成本"的说法必须撤回 | `reports/193` §2.4；证据 JSON `checks.roce_analysis` |
| I-VOTEPRICELAG | ⚠️ **判决票数变化 ≠ 价格变化——必须分别报告并做差**。海康：买方票数 **5 → 2（腰斩）**，而 **8 份首档中位 30.50 → 30.50（一分没动）**。这与美的的 `I-DIAGNOSISPRICE` 是同一种病：**诊断全换了，价格没换**——8 份的价格坐标被第一轮的 30.50 锚死了。真实下修藏在核验官那里（A 29.50、中枢 31.0）。规则：报告收尾必须并列给出「判决分布变化」与「首档中位变化」两个数；**若前者变动 >50% 而后者变动 <3%，必须在报告里显式点破锚定效应** | `reports/193` §6；证据 JSON `normalization.round1_comparison` |
| I-NORMALIZEDCLUSTER | **7 份独立给出的正常化 E 全部聚在同一个窄区间，往往意味着集体锚定了最近的八个季度**。海康：正常化归母 **155–175 亿（中位 165、EPS 1.80），没有一份把 120–140 亿当主情景**——而 **2022–2024 年实际毛利率就在 42.29%–44.44%**。核验官补上关键一步（0/8 走到）：**回到 2024 谷底 119.8 亿时，现价 PE = 26.17 倍**；给谷底 EPS 18–20 倍则合理价 23.5–26.1 元，现价高 31%–45%。配套：**把 TTM DPS 1.30 放在谷底 EPS 1.307 上，派息率是 99.5%** —— 高股息叙事建立在周期高峰利润上。规则：报正常化 E 必须同时给"**谷底年 E 下的现价 PE**"这一列 | `reports/193` §2.2；证据 JSON `checks.pe_percentile_debunked` |
| I-MINORITYCASH | ⚠️ **净现金含少数股东权益时，正确做法是"从现金里剔少数股东"，不是"再从 EV 里减一次"**。海康：净现金 317 亿含**少数股东权益 92.7 亿** → **归母口径净现金 224.3 亿（占市值 7.2%，不是 10.1%）**；**正确 EV = 3,135 − (317 − 92.7) = 2,911 亿 → EV/TTM 归母 16.37x**。若错误地从 2,818 再减 92.7 得 2,725 亿、15.32x，**方向错了**（市值已是归母股权价值，317 亿现金却是合并口径）。差别约 3%，但足以把"便宜"修正成"合理"。**配套另一条：`PE × EPS + 净现金` 是重复计算现金**——P/E 乘出来已是股权价值，现金已在股价里；只有 EV/EBIT 才能单独加回净现金（海康这轮段永平犯了这个错，抬高约 3.5 元/股） | `reports/193` §4.1；证据 JSON `checks.caliber_corrections` |
| I-BOTHMODEL | **"存量风险"与"流量风险"要分开测，市场常盯错地方**。海康存货 333.34 亿：**统一减值测算（25% 税）5%/10%/20% → 税后 12.50/25.00/50.00 亿，占 TTM 归母 7.0%/14.1%/28.1%**（存量、可承受）；但**真正的杀手是毛利率从 49% 回到 43% 带来的 40–70 亿流量冲击**（按 TTM 营收 1,007.9 亿算，−6.05pp = −60.98 亿毛利、税后 −45.73 亿、归母 132.17 亿、现价 PE **23.72x**）。李录原话：**"海康存货一年转 4 次、不是呆滞品，会计减值有限；但低价库存这个『利润蓄水池』一旦反向放水，是逐年渗漏的。"** 规则：凡存货异常放大，必须同时给"存量减值"与"流量毛利回吐"两套测算，且不得把两者简单相加（可能是同一轮下行的不同会计表现，会重复计算） | `reports/193` §2.3；证据 JSON `checks.inventory` |
| I-MASTERHANDOFF | ⚠️ **Agent 结构化返回失败时，它的 .md 往往已完整落盘——必须读盘补齐，否则统计全错**。海康本轮：**磁盘 8 个 .md 全在，但传入核验官的 JSON 只有 7 份（李录返回 null）**；核验官如实报出"收到 7 份"并拒绝替第 8 位编名字（行为正确），**但它据此算出"首档中位 30.00、下移 1.6%"；补入李录 31.00 后 8 份中位是 30.50、与第一轮完全相同** —— 这个差异恰好抹掉了本轮最重要的发现（`I-VOTEPRICELAG`）。规则：① 派核验官前做「磁盘 .md 数 == 传入条数」比对；② **核验官报"份数不齐"后，主控必须读盘补齐并重算关键统计**；③ 补齐后的结论若与核验官不同，报告必须显式写明 | `reports/193` §7；证据 JSON `checks.lilu_missing_from_json` |

## 50. 2026-11-26 净现金是缓冲垫不是余钱 / 增量ROCE分母混现金 / 税盾漏算（晨光第二轮；`reports/194`）

> 背景：晨光 `reports/180`（5 买、1 观察、2 不买，首档中位 21.50）把「净现金 58.3 亿 = 市值 27.5%」当核心安全边际。第二轮 8 份首档中位 20.75，**按"现价是否建仓"这个唯一可执行口径，8/8 全部不买**。

| # | 约束 | 依据 |
|---|---|---|
| I-CASHISCUSHION | ⚠️ **"净现金占市值 X%"必须先与「分红+回购」放在同一张表里验真，否则会把缓冲垫当余钱**。晨光：**分红 9.15 亿 = 归母 69.8%、CFO 40.1%；分红+回购上限 19.15 亿 = 归母 146%、CFO 84%；实际（回购年化 4.8 亿）14.0 亿 = 归母 106%、CFO 61%、FCF 78%** → **58.3 亿每年净积累只有约 3.8 亿，大头是过去一次性堆起来的存量**（重建 2021–25：CFO 101.0 − 分红 31.1 − capex 25 ≈ 44.9 亿，与账面吻合）。**可分配超额现金估计只有 20–30 亿（2.2–3.3 元/股），不是 6.37 元/股。** 后果表：净现金 58.3 → EY **11.06%**；52 → 10.62%；**30 → 9.34%**；**20 → 8.85%** —— 而当事大师的门槛是 12%、下限 10%，**换中性口径连他自己的及格线都不到**。配套必查：**应收 55.4 亿**（102 亿收入、6.48% 毛利率的政府采购分销商，应收是它存在的前提；派掉的现金营运资本从哪来？） | `reports/194` §2；证据 JSON `checks.the_biggest_correction` |
| I-INCCASH | ⚠️ **"增量 ROCE 低于资本成本"这个高频结论，必须先检查 ΔCE 里有多少是现金**。晨光：6 家把「2019→2025 增量 ROCE = 7.12%」当全篇最硬的否定证据（芒格称"全部数据里最伤的一条"）。**但 ΔCE 57.6 亿里约 45 亿是现金、只有 7–8 亿是经营资本**（重建：2021–25 CFO 101.0 − 分红 31.1 − capex 25 = 44.9 亿变现金；2016 年 CE 25.5 说明早年没有多余现金）→ **经营性增量 ROCE ≈ 43.8%，不是 7.12%，差 6 倍且方向相反**。**但这条也不站在多头那边：一家增量 ROCE 43.8% 的公司却分红 70%，等于管理层自己承认"没有 43.8% 的项目了"。** 准确诊断 = **存量 36%、历史增量 44%、边际回报 <8%（由高分红率反证）**。规则：算增量 ROCE 前，先看 `ΔCE` 与「CFO − 分红 − capex」是否量级相当 | `reports/194` §4.3；证据 JSON `checks.roce_double_correction` |
| I-TAXSHIELD | ⚠️ **"如果当年毛利率没跌，利润会是多少"这类反事实，必须做税盾调整**。晨光：7 家都用"负担绝对额固定"的插补法得 **25.27 亿，是错的**——等于让多出来的 12.18 亿毛利免税。**正确解：`13.1 + 12.18 × (1 − 25%) = 22.23 亿`，净利率 8.86%。** 而 22.23 亿**比 2021 峰值 15.2 亿还高 46%** —— 收入 +42.6% 和费用率改善 1.46pp 都真实发生了，本该把利润推到历史新高；是毛利率的 −4.85pp 把 9.1 亿税后利润全部抹掉还倒欠 2 亿。规则：任何"若 X 不变则利润为 Y"的假设，必须显式乘 (1 − 税率) | `reports/194` §5；证据 JSON `checks.revenue_profit_gap` |
| I-SEGMENTBREAK | ⚠️ **分部的"9M 同比"会掩盖"最近单季已断裂"——必须单列 Q3**。晨光学生文具：**9M −0.03% / 毛利率 34.62%（−0.95pp），而 Q3 单季 −3.2% / 31.90%（−2.70pp）** —— **Q3 收入降幅是 9M 的 100 倍、毛利率降幅是 2.8 倍。这是断点，不是平稳。** 学生占纯晨光毛利 31.5%。**若斜率延续 12 个月：税后 −0.96 亿 = 纯晨光净利 −9.7%，按 14× 是 −1.47 元/股，SOTP 中枢 24.84 → 23.37；现价 23.20 就从折价 6.5% 变溢价 0.7%。** 7 家全部只引 9M 的平均数（连唯一读透 9M 的李录也是）。规则：任何"分部企稳"的结论，必须给「9M 平均」与「最近单季」两列并列 | `reports/194` §3；证据 JSON `checks.the_missed_accelerating_signal` |
| I-SEASON | ⚠️ **买入触发条件必须避开季节性低点，否则"价格+基本面双确认"会退化成裸价格单**。晨光：**Q4 是毛利率最低的季节（2025Q4 为 15.54%）**。巴菲特要求「2026Q4 毛利率 ≥19.3%」（需 +3.76pp，**永不触发**）；费雪要求「连续两季 ≥19.5%」（含 Q4 的任何窗口必失败）；马克斯要求「2026 年报 ≥19.2%」（需 Q4 ≥18.0%，极难）。**三家都写了"双确认"，实际结果是裸价格单。** 配套：**2026 全年毛利率完全由 Q4 决定**——Q4 重演 15.54% → FY 18.30%（比 2025 还低）；Q4 做到 18.0% → FY 19.05%。而 7 家反复引用的"9M 19.51%、只降 0.11pp 是企稳证据"**是三个季度的平均数，第四季度这个低点根本还没进来** | `reports/194` §7；证据 JSON `checks.three_extra_findings` |
| I-SUBBREAKUP | **分拆/剥离类催化，必须算「剥离后母公司剩多少倍」，否则会把"倍数释放"当成"价值释放"**。晨光：**纯晨光隐含倍数只有 12.45×**（按科力普 30/九木 6/净现金 52 反推 124.0 亿 ÷ 9.96）。**分拆后剩一家 36.6% 毛利率、零增长、学生人数逐年下降的公司，市场现在给 12.4×，而 3 家认为该值 15–19× ——"释放价值"等于要求市场在剥离掉唯一正增长业务之后把剩余业务倍数上调 21%–53%。** 真实释放只有"科力普拿 IPO 溢价"这一块（10–31 亿 = 1.1–3.4 元/股）；**上限 38.2 亿（14×）= +0.9 元/股，下限 21.8 亿（8×）= −0.9 元/股，是个对称期权不是重大催化**。配套算术纠错：**分部加总时九木（渠道口径）与晨光科技（线上渠道）已包含在产品线里，再加一遍会凭空多算 13–23 亿** | `reports/194` §4.4；证据 JSON `checks.split_up_sotp` |

## 51. 2026-11-26 Agent 返回 null 时必须查根因并重跑（不是读 .md 绕过）—— 本轮 13 家暴露 8 次，其中 1 次造成实质错误

> **事故**：13 家 × (8 大师 + 1 核验官) 的 workflow 里，共 **8 个 Agent 的结构化返回丢失**（`masters` 少 6 份、`audit: null` 2 次）。**它们的 `.md` 全部完整落盘**（13–16KB / 401–828 行）——**Agent 把活干完了，只有 typed return 丢了**。我当时的处置是"读 .md 手工摘录"，**既没查原因、也没重跑**。结果在神华 188 造成两处实质错误（见下）。

| # | 约束 | 依据 |
|---|---|---|
| I-NULLRETRY | ⚠️ **Agent 返回 null 时，第一动作必须是「查根因 + 重跑」，不是"读落盘文件绕过"。** 顺序：① 核对磁盘 `.md` 是否完整（判"活干完了没"）② 用**受控二分**定位是哪条 schema 约束炸的 ③ 换可用 schema **重跑** ④ 重跑结果与 `.md` 互校 ⑤ **在重跑成功之前，禁止用少于规定份数做任何统计聚合**。神华 188 的反例代价：漏掉芒格的「不买」、并把买点从核验官真实的 **A 28 / 24 / 20** 改写为我自造的 **35 / 30 / 26**（中枢差 18%，且前者是本轮结论核心） | `reports/188` §9；证据 JSON `checks.post_hoc_correction` |
| I-SCHEMAENUM | ⚠️ **subagent 结构化返回的失败模式已定位：`enum` 约束 + 嵌套对象数组同时存在时会炸**。受控实验（同一文件、同一 Agent、逐项二分）：原 schema（enum + `buy_points` 嵌套数组）→ **null**；只去 `additionalProperties:false` 保留 enum → **null**；**去 enum 保留嵌套数组 → OK**；**保留 enum 去嵌套数组 → OK**；纯文本无 schema → **OK**。→ **去掉任一项即恢复**。改用**扁平 schema（无 enum、无嵌套对象数组，全部 `string`/`number`）后，本轮 8 个丢失的返回全部 try-1 成功、零失败**。规则：跨 4 家以上批量跑时，**默认用扁平 schema**；需要枚举时把枚举写进 prompt（"只能填这四个词之一"）而不是 schema | 同上；`reports/188` §9.3 |
| I-COUNTGATE | ⚠️ **"份数核验"必须是硬闸门，不是注脚。** 本轮三次栽在份数上：① 神华 188（7/8，我没补）② 国贸 192（5/8 传入，核验官读盘补到 8）③ 海康 193 / 晨光 194（7/8，我读盘补了但**中位数算错**——海康补入李录 31.00 后中位从 30.00 变 30.50，**恰好抹掉"票数腰斩而首档中位一动没动"这个核心发现**）。规则：**聚合前必须打印"磁盘 .md 数 == 传入条数 == 参与统计条数"三个数**；三者不等就停下来补齐，**不许带病聚合** | `reports/188` §9、`reports/193` §7、`reports/194` §10 |
| I-SELFCONSTRUCT | ⚠️ **绝不允许把自己的推算写成"核验官裁决"。** 神华 188 初版：核验官返回 null，我仍写出"核验官裁决…T1 35 / T2 30 / T3 26"，而 audit.md 里真实是 **A 28 / 24 / 20**。这比"缺一个 Agent"严重得多——**缺份数读者看得出来，伪造归属看不出来**。规则：**任何标注为"某某 Agent 的结论"的内容，必须有可点开的出处（文件名 + 行号或原文引号）**；出不出来源的，改写成"主控推算"并显式标注 | `reports/188` §9.2；证据 JSON `checks.post_hoc_correction.two_substantive_errors` |

## 52. 2026-11-26 「不买」不等于「永远不买」——判决标签必须拆成「现价动作」与「触发条件」两个维度

> **事故**：用户在读到「芒格（神华）不买，35 / 31 / 27」时质问："不买为什么又跟着买点？到底买还是不买？"——**这个质问是对的，问题在我把两个正交维度压成了一个词。**

| # | 约束 | 依据 |
|---|---|---|
| I-VERDICTDIM | ⚠️ **判决必须拆成两个独立维度，不能用一个词同时表达。** 维度一：**现价这一笔做不做**（做 / 不做）；维度二：**有没有可执行的买入价**（有 / 没有）。四组合才是完整信息：①**买入**（现价做）②**观察等待**（现价不做，跌到 X 价 + 常规条件做）③**现价不买**（现价不做，跌到 X 价 + **更严条件**做，如低于清算值 / checklist 全绿 / 等四档数据）④**否决**（**没有价格能触发**，生意模式或能力圈被否，不给买点）。**本轮 13 家共出现 6 次"不买"，其中 4 次是类型③（给了买点）、2 次是类型④（没给），而我原来一律写成"不买"** | `reports/188` §0.1、`reports/189` §0.1、`reports/190` §0.1、`reports/191` §0.1 |
| I-BOTHTRUE | **「不买」与「给买点」并存不矛盾——它们回答的是两个不同问题**。神华芒格原文：「**维持不买，买点整体下修约 3 元（35 / 31 / 27）**」+「总仓位上限 **8%**」→ 他说的是「**51.82 这一笔我不做；跌到 35 且五条 checklist 全绿、注入资产分部 EBIT 披露、ROCE 止跌，我做，最多 8%**」。**他给的是价格上限，不是价格地板。** 大秦段永平同型：「维持不买，但把三档从 3.85/3.45/3.05 下修到 3.00/2.70/2.40，上限从 5% 降低」。规则：报"不买"时必须紧跟一句「**那什么价、什么条件、多少仓位会让你买**」；答不出才是真否决 | `reports/188` §0.1 |
| I-SAMEWORDDIFF | ⚠️ **同一个词被不同人品出了相反含义，报告必须逐案引证而不能统一翻译**。海螺同一家公司：「段永平：不买——**不是'等更好买点'那么简单，而是海螺先被'生意模式'挡住**」（类型④，不给价）；「费雪：判决改成明确不买——**但买点从 13.00–14.80 下修到 10.00 / 8.80 / 7.50**，三档全压在清算线之下」（类型③，给价）。**费雪的逻辑是"生意不行，但跌破清算值 10.95 元我买的是资产不是生意"** —— 这与段永平是两种完全不同的世界观，压成同一个"不买"会让读者无法分辨。规则：**每个"不买"都必须附原文引证 + 归入四类之一**；不得用统一话术翻译 | `reports/191` §0.1 |
| I-QUOTEFIRST | **凡"某人说 X"，必须能点开原文；写不出引证的，改写成"主控推算"。** 承接 `I-SELFCONSTRUCT`（§51）：造假归属比缺份数严重得多。本条补充**可执行格式**：`人名 + 文件名 + 原文引号 + §小节`。本轮补救时，4 份报告的每个"不买"都补上了逐字引证（188 芒格 / 189 段永平+费雪 / 190 费雪 / 191 段永平+费雪） | `reports/188`–`191` §0.1 |

## 53. 2026-11-26 13 家交叉审计：归属篡改 9 家、丢大师 2 家、定类错 4 家（`reports/195`）

> 用户要求「再派几个 Agent 审一审，看有没有在传输中搞错、有没有乱改结论或漏掉」。13 个独立审计员逐家比对 报告 / 8 份大师 `.md` / `audit.md` / 证据 JSON 后：**12 家有实质问题**。这不是个别粗心，是三条系统性病灶。

| # | 约束 | 依据 |
|---|---|---|
| I-ATTRIBFAB | ⚠️ **核验官返回 null 时，绝不能用别处的数字补位后保留"核验官裁决"标签。** 13 家里有 **9 家**犯此错：紫金（侦察员 s6 的 EV/EBITDA 表）、宇通（**格林布拉特的 26.75/24.30/21.80 顶替核验官 24.00/20.50/17.00**，连 PB 都照搬）、大秦（格林布拉特的边际算术）、宁沪（格林布拉特的三档 12 项派生值全同）、海螺（巴菲特的清算表 + 中枢 15.0 顶替核验官 16.0）、国贸（李录七情景 + 格林布拉特分部加总，且把核验官「SOTP 无法做」反写成其成果）、海康（B 档 26.50 与段永平完全重合）、晨光（斯利普的"三层确认"）、神华（我自造的 35/30/26）。**统一病灶：`audit: null` 后拿别处数字补位，却没摘掉"核验官"标签。** 规则：**任何 Agent 结论必须能点开"文件名 + 行号 + 原文引号"；补位的数字一律改标「主控自建」** | `reports/195` §2.1 |
| I-DROPMISS | ⚠️ **"磁盘 .md 数 == 声称份数"这个闸门，我在 2 家上没守住，而漏掉的人恰好翻转分布。** 东鹏：磁盘 8、声称 7，**漏斯利普**（12,979 字节、19:27 落盘，早于报告 19:33）→ 真实是 **7 人现价就在买 H**，报告写「4 买」。福耀：磁盘 8、声称 6，**漏段永平 + 马克斯** → 这两人恰是**仅有的两张拒绝 H 现价触发**的票，删掉他们使构成从「5 买/3 观察」翻成「4 买/2 观察略偏多」。规则：承接 §51 `I-COUNTGATE`——**聚合前打印三个数（磁盘/传入/参与），不等就停**；漏掉的人必须读盘补齐并重算中位与分布 | `reports/195` §2.2 |
| I-V1ASV2 | ⚠️ **"分批买入"这个词要看它挂在哪：现价挂 1% 就是 V1，首档 33 元而现价 34.21 就是 V2。** 两个方向都犯过：①**把 V1 写成观察**——紫金格林布拉特/马克斯「分批买入、T1=现价 22.97、仓位 1%」被写成 0 买；东鹏 7 人 H 现价已在首档×1.03 内被写成 4 买。②**把 V2 写成 V1（虚增买入）**——海康费雪原文三处「34.21 只观察，不追」却被算进「2 买」（真实 1 买）；晨光马克斯原文「23.20 元我一分不买」「分批买入」这个词在他 .md 里出现 0 次，却被写成「1 分批买入」。规则：**V1 的唯一判据是「首档 ≥ 现价 × 0.97」，不看自述标签** | `reports/195` §2.3 |
| I-V4NEVER | ⚠️ **13 家 104 格，V4 否决 = 0 人次。** 8 位大师**从未说过"任何价格都不买"**。旧报告里出现的「否决」「生意层面否决」全部是把 V3 误读成 V4：宁沪费雪（原文给了 8.80/7.90/7.00 + 4.5% 上限）、海螺段永平（原文给了 12.00/10.50/9.00 + 1.0/1.5/2.5% 仓位）、国贸段/芒格/李录（买点以土地年限披露为前置）。规则：**V4 必须同时满足"未给任何可执行买点"且"理由在生意模式/能力圈"**；只要写出一个价格，就是 V3 | `reports/195` §5、`docs/runbooks/verdict-taxonomy.md` §五 |
| I-FIVEFIELDS | **判决章节必须给全五个字段，缺一即不合格。** ①判决分布 `V1 n / V2 n / V3 n / V4 n`（不许用「买/观察/不买」旧标签）②首档中位（具体价格）③核验官买点 `T1 x / T2 y / T3 z` + **`audit.md` 行号**④现价 vs 核验官中枢的折溢价 % ⑤每位 V3/V4 的「什么价、什么条件、多少仓位会让你买」+ 原文引证。13 份报告**没有一份给全过**；海康是唯一主动纠正核验官中位数的（把 7 份的 30.00 改为 8 份的 30.50） | `reports/195` §1 |
| I-AUDITVALUE | **核验官自己也会算错，它"自打折扣"的那几句往往最值钱，最容易被主控丢掉。** 实例：海康核验官写「实际只有格林布拉特 34.21 T0 是当前价买入……这个『2 买』非常弱」——被我整块删掉，反而拿裸票数当题眼「5→2 腰斩」；晨光核验官写「20.60 不是有坚实推导的价格，是**折中价**」「安全边际是名义上的」「若七家现金口径成立，首档应为 21.0」——被删，我的核心买点正是那个数；国贸核验官写「现价隐含要求回报：20 年 → 1.16%，低于 10Y 的 1.59%」——被换成单点「隐含 48.5 年」，丢掉了不依赖该参数的最强结论。规则：**核验官的"我可能错在哪里"整节必须原样保留** | `reports/195` §4 |

## 54. 2026-11-28 更新日志体检：新股 TTM 被 num=1 截断 / 股本名称后缀误杀 / 日志无轮转 / 归档校验吃内存（`reports/196`）

> 用户要求「查这次的更新日志有没有问题」。1000 份运行日志取证 + 源侧直连复现后，**三个"数据不足"里两个是代码 bug、一个是真·停牌**；另修了日志轮转与内存的有界化。限速按用户指示未动。

| # | 约束 | 依据 |
|---|---|---|
| D27 | ⚠️ **财务请求的 `num` 必须由"本地已有几期"决定，不能写死。** sina 按 `num` 截断、`akshare_eastmoney` 忽略 num → 新股首次入库走增量路径时只拿到 1 期，且 `report_date > latest_local` 过滤让历史**永久**补不回。判据 `FINANCIAL_HISTORY_READY_PERIODS=10`：≥10 期才给 `num="1"`，否则 `"1000"` 且**整段写回**（不再按最新期过滤）。存量入口：`vd.bat data replenish_missing_core_data`（并入"已上市且某表 1~4 期"的股票，回报 `history_backfill`） | `reports/196` §1.1/§2.1；`app/core/update_parts/financial_history.py` |
| D28 | ⚠️ **公司简称比对必须剥监管后缀，且全仓只能有一个口径。** 科创板/创业板行情简称带 `-U`(未盈利)/`-W`(同股不同权)，交易所清单是干净简称；旧实现只剥 `ST/XD/XR/DR/N/C` 前缀且用严格相等，10 只被误判 `name_mismatch` 拒收回填；同时适配器（严格相等）与 `scripts/rebuild_share_capital.py`（子串容忍）已经分叉。唯一实现：`app/core/share_name.py`（`clean_share_name` / `share_names_match`，任一侧清理后为空 → 不匹配） | `reports/196` §1.2/§2.2 |
| D29 | **"源侧尚未发布到目标日 N 只"这类日志必须打代码，不能只打只数。** 实测 2 只 = `600381 *ST春天`、`603398 *ST沐邦`，腾讯 fqkline 最后一根就是前一交易日（\*ST 停牌），属正常；只有只数时无法自证，每次都要反推 | `reports/196` §1.3；`app/core/update_parts/prices_step.py::qfq_lag_summary` |
| D30 | **审计日志必须按大小轮转，且成功路径不许逐请求打 INFO。** `auto-update-child.log` 旧实现裸 `open("a")` 跑成 108.9 MB/142 万行；其中 41% 是价格逐请求两行 INFO、14,456 条 akshare 内部 `SettingWithCopyWarning`、每次请求一行 `httpx` INFO。现：`app/core/log_setup.py`（50 MB×3 滚动 + `silence_known_noise()`）、价格类逐请求日志降 DEBUG（失败/合法空/异常**保持 INFO**） | `reports/196` §2.3 |
| D31 | ⚠️ **任何"逐行把 payload 拉回 Python 算 hash"的校验都是内存地雷。** `_archive_hash_mismatch_rows` 旧实现 `SELECT raw_response_hash, payload FROM raw_response_archive_all ...`，正式库归档 26 GB BLOB，实测把 Web 进程推到**峰值工作集 6,775 MB / 私有 7,686 MB**。现改为 DuckDB 内 `sha256()` 聚合只回 COUNT，无 `sha256` 时退回**键集分页**（500 行/页）。同族教训见 D19（executemany 按 450KB/行堆积） | `reports/196` §2.4；`app/core/data_quality.py` |
| D32 | **更新后的筛选体检是全库最重的一次聚合：算完要把内存还回去。** `DuckDBStore.release_memory()`（`gc → CHECKPOINT → gc`，零等待试写锁、绝不抛、不推进 `content_epoch`）由 `app/web/main.py` 在结论落库后调用；它只降"峰后残留"（1.38 GB 私有），**不降峰值**——峰值要靠 D31 与未来的增量账本（D1 设计见 `.planning/2026-11-28-memory/audit.md`） | `reports/196` §2.4 |
| D33 | **`update.py` 行数棘轮 `UPDATE_PY_MAX_LINES=5226` 在 HEAD 上是红的（5261 行）**，本轮把新逻辑搬进 `update_parts/financial_history.py` 后降到 5187 行、棘轮转绿。新增更新逻辑一律先想 `update_parts/`，不要靠上调上限。另：`test_update_structure.py::test_getsource_sites_match_registry` 在 HEAD 也红（`tests/regression/test_floating_blacklist_rules.py:238` 未登记），待单独处理 | `reports/196` §2.1/§4.4 |

## 55. 2026-11-30 更新流水线六项修复：价格守卫降级合并 / retry 解耦 / 状态提升 / raw+qfq 门禁 / 内存配额 / lineage 流式（`reports/198`）

> 起因 `reports/197`：一天跑了两轮共 214.5 分钟、两轮都记 partial、`last_success_at` 停在 11-28，日志 99.8% 是噪音，Web 进程峰值 7.4 GB。

| # | 约束 | 依据 |
|---|---|---|
| D34 | ⚠️ **"全历史替换会丢掉本地更早的历史"不是失败，是必须降级为合并。** 源侧历史起点晚于本地最早日期时（600801 华新水泥 1994-01-03 vs 源侧 1994-12-12、600826 兰生股份、600838 上海九百），`_assert_price_full_replace_safe` 现在返回 `False` → 走 `ON CONFLICT DO UPDATE` 合并（本地老历史保留、新行照收），只有"远端行数 < 本地×0.5"与"trade_date 全空"两种**疑似坏响应**仍然 fail-closed 抛错。**只有守卫返回 True 才允许 DELETE** | `reports/198` §1.1；`app/core/update.py` |
| D35 | ⚠️ **"有到期重试"不等于"要整轮重跑"。** 3 只股票失败曾让调度器把 66.8 分钟的完整流程又跑一遍（价格阶段把 5,429 只全部重抓）。现在 `flow.py` 有 retry-only 快路径：`retry_tasks` 非空 ∧ `new_trading_days==0` ∧ 本地价格已达目标交易日 → 只跑 `retries` + 其 `recompute_codes` 的指标重算，其余步骤 `skipped/reason=retry_only_cycle`。判据异常一律回落正常路径（只提速，不决定"要不要更新"）；`max_stocks>0` 的有界更新不吃快路径 | `reports/198` §1.2；`app/core/update_parts/flow.py` |
| D36 | **重试补完必须提升整轮状态，否则 `last_success_at` 永远停在旧日期。** `prices` partial/failed ∧ `retries.still_failing==0 ∧ succeeded>0` → `prices.status="success"` + `status_before_retry_promotion` + `promoted_after_retry=True`，再算 `aggregate_job_status`。`last_success_at` 的唯一写点是 `app/core/auto_update.py:428`，条件恰为 `status=="success"`，不需要另加写点 | `reports/198` §1.3 |
| D37 | ⚠️ **收盘后启动必须等 qfq，不能只看 raw。** 2026-11-30 15:38 启动时 raw 基本齐（只缺 3 只）而 **qfq 未到 5,434 只** → 全市场 qfq 滞后 → 待重算队列被 2,000 上限截断丢弃 3,431 只，指标停在旧复权价且不自愈。`auto_update_is_due()` 现在要求 raw 与 qfq 在目标交易日的覆盖率**都 ≥95%**；`retry_list` 有到期任务仍直接放行；分母为 0 / 查询异常 / **本地 ≥21:30** 三者回落 `MAX(price_daily_raw)` 旧判据（防源侧整天不发 qfq 把更新永久卡死） | `reports/198` §1.4；`app/web/main.py` |
| D38 | **DuckDB 峰值内存是配额决定的，不是算法必需。** `duckdb_memory_limit` 8GB → **3GB**：全量 `build_data_quality_status` 峰值 7,805 → 3,525 MB（-55%），耗时 8.9 → 9.4s（+6%）；单条 lineage 查询 8GB 档 7,131 MB / 3GB 档 3,097 MB。旧注释"4GB 并发实测 OOM"来自 `executemany` 时代（D19 已修，现行写入走 pandas register + INSERT SELECT），**不能再当保留 8GB 的依据**。`update.duckdb_memory_limit` 仍 8GB（写路径未实测，另行裁定） | `reports/197` §5、`reports/198` §1.5 |
| D39 | ⚠️ **"每次重试都打日志"是契约，不许降级；要去掉的是"原文多行 + 进程路径"。** `test_writer_connect_retry_visibility.py` 钉住 2026-11-22 静默卡 52.65s 的教训。降噪只做三件事：①子进程 `_configure_update_logging()` 也调 `silence_known_noise()`；②CLI 用 `_compact_update_report()` 把 `steps.*.results` 压成 `{count,status_counts,sample_codes}`（子进程 stdout 就是运维日志，逐股明细曾占 61%）；③`_one_line_lock_reason()` 把 DuckDB 三行锁消息切成一行、不记录持锁进程路径与 PID | `reports/197` §4、`reports/198` §1.6 |
| D40 | **lineage 体检不许物化 2,500 万行。** `build_data_quality_status` 的 lineage 拆成 3 条流式聚合（哈希形态一次 `COUNT(*) FILTER`；orphan 用 `ANTI JOIN fetch_batch`；归档四格一趟同时取正数/空 payload 哈希集），7 个计数与旧实现逐字相等；8GB 档峰值 7,131 → 4,680 MB、3.98 → 2.92s。**3GB 档的地板是 `raw_response_archive.payload`（4.2GB BLOB、单 row group）本身**——再降只能加"payload 长度列"让体检不碰 BLOB（独立任务） | `reports/198` §1.7/§3.2；`app/core/data_quality.py` |

## 56. 2026-12-02 日志链路守护 / 价格阶段分段计时 / 状态页日期兜底（`reports/200`）

> 起因 `reports/199`：12-01 更新成功但暴露三件事 —— 日志链路会静默死亡、价格吞吐三日下滑且无法归因、状态页横幅把 `—` 当事实展示。

| # | 约束 | 依据 |
|---|---|---|
| D41 | ⚠️ **"进程还在跑"≠"日志还在写"。** 2026-12-01 22:59:38 之后 Web 进程 75 分钟、150 次请求、`start.log` 增长 **0 字节**，而服务完全正常（`/api/health` 200、句柄仍被占用、磁盘 114GB 空闲、stderr 行缓冲已验证）。根因未定位（`release_memory()` 隔离不复现），但机制已复现：**fd 2 被关闭 → logging 静默丢弃**。因此 `start_log_watchdog()` 常驻：每 5 分钟写 `[heartbeat] pid=… threads=…`、写后**显式 flush** 再比对文件字节数，`after <= before` 即挂 `RotatingFileHandler(data/logs/app-fallback.log)` 并留 `[日志链路失效]`。**`app-fallback.log` 不存在才是健康状态** | `reports/200` §1；`app/core/log_setup.py::start_log_watchdog` |
| D42 | **价格阶段的耗时必须拆成"抓取/写库/排队·限速"三段并每轮打一行**，否则吞吐下滑无法归因（逐请求日志已按 D39 降 DEBUG）。`PricePhaseTimer` 只包 IO、不改并发与限速；口径边界：抓取段含适配器内部限速等待 → "排队/限速"是**下界**，并发>1 时抓取为各线程之和、可能大于墙钟 | `reports/199` §2、`reports/200` §2；`app/core/update_parts/prices_step.py` |
| D43 | **归档热表轮转阈值下调到 2 GB / 40k 行**（原 5 GB / 100k）。11-28→12-01 吞吐 4.80→3.33→2.60 req/s 与热表涨到 4.83 GB 同向，但合成实验（PK+20KB BLOB，5k/20k/50k 行单行提交 5.4/9.1/6.2 ms）**未复现**该机制 —— 因此这是**假设驱动、可回滚**的改动，不是已证实的因果。判据：下次更新吞吐若回到 4.5+ req/s 即验证；否则看 D42 的拆解行 | `reports/200` §2；`app/core/storage/duckdb_store.py` `_RAW_ARCHIVE_ROTATE_*` |
| D44 | **占位摘要不许把 `—` 当业务事实。** `_lightweight_summary()`（缓存冷启动/更新持锁期间返回）原先给 `"dates": {}`，而 `minimum_data_readiness` 从 startup_readiness 复制且 `ready=True` → 前端走"数据可研究"分支 → 横幅「价格截至 —」。现在：①占位摘要用一条 SQL 取四个单列 MAX 填真日期（异常回落 `{}`，绝不 500）；②`readiness["checking"]=True` 消除"ready 且 checking"矛盾；③前端三级兜底（`dates` → `price_freshness.price_latest_date` → 「正在核对数据…」） | `reports/199` §3、`reports/200` §3；`app/web/api/data_status.py`、`frontend/src/views/DataStatusPage.vue` |

## 57. 2026-12-02 值守机制：外部计划任务守护 / health 语义 / qfq 退避 / 启动门禁 / 日志守护自愈（`reports/201`）

> 起因：用户指出"进程卡死运行一天你都不知道"。当天实况：14 轮更新、qfq 停在 51%、health 更新期间 503、日志守护误报一次。

| # | 约束 | 依据 |
|---|---|---|
| D45 | ⚠️ **"服务在跑"必须能被机器判定。** 装 Windows 计划任务 `ValueDashboard-Watchdog`（每 5 分钟）跑 `scripts/watch_service.py`：8 项体检写 `data/logs/watchdog.log`（一行一 JSON）。FAIL 判据：health 连不上 / 心跳 >12min / 更新中 >240min / **更新中子进程日志 >20min 不动**（最难发现的卡死）/ 进程不在。**`--fix` 默认关闭**，只在 health 连不上时重启 | `reports/201` §1.1/§3；`scripts/watch_service.py`、`docs/runbooks/service-watchdog.md` |
| D46 | **`/api/health` 不许用 503 表达"业务降级"。** 进程能应答就 200，降级写进 `status="degraded"` + `degraded_reasons`（`auto_update_running`/`db_locked`/`readiness_checking`）+ `auto_update.elapsed_seconds`。否则"正在正常更新"与"进程挂了"不可区分（12-02 更新期间实测 503）。写窗口内**不做** DuckDB 探针（读连接退避 5s 会把毫秒级探活拖成秒级） | `reports/201` §1.2；`app/web/main.py::health_check` |
| D47 | ⚠️ **收盘后"raw 齐了但 qfq 没发布"不是该跑整轮的理由。** `auto_update_due_reason()` 拆成 `retry|raw|qfq|""`；`qfq` 一律**不起整轮**（整轮重抓 5,430 只 raw+qfq，qfq 覆盖率一分不涨 —— 12-02 实测两轮共 98 分钟、51%→51%），按 **15→30→60 分钟**递增退避等源侧；`""` 时退避复位 | `reports/201` §1.3；`app/web/main.py::_auto_update_scheduler_loop` |
| D48 | **启动触发也要问到不到期。** 旧行为"只要 enabled 且未暂停就无条件跑一轮"，12-02 重启实测白跑 **13.9 分钟**（`价格更新完成: 成功 2`，其余是 5,582 只股票全集/元数据/CSRC/公告/ETF/指数估值/指标重算）。现由 `_should_run_startup_update()` 决策，且**判据抛异常时回落到"跑"**（宁可多跑，绝不因判据出错就不更新） | `reports/201` §1.4；`app/web/main.py` |
| D49 | **日志守护不许按"文件字节数"判活。** 12-02 17:27 按 `st_size` 判定误报一次"链路失效"。现在心跳带 `seq=<n> at=<ts>` 唯一标记，写完 flush 后**回读末尾 256 KB 找本轮 seq**（两次、间隔 1s 宽限）；兜底 handler **必须可卸载**，恢复后自动摘除并记 `[日志链路恢复]`，避免长期双写两份日志 | `reports/201` §1.5；`app/core/log_setup.py` |

## 58. 2026-12-02 二轮复查：qfq 配额自锁 / 三处结构性卡死 / 两处"监控在骗人"（`reports/202`）

> 用户要求"检查两遍"。第一遍静态锁审计（`.planning/audit-stall-20261202.md`），第二遍实跑三项更新并核对数据。

| # | 约束 | 依据 |
|---|---|---|
| D50 | ⚠️ **"配额用尽"必须有时间维度，否则就是自锁。** `qfq` 追平判据原来只认"同一 (raw,qfq) 水位 + 同日 + 次数≥上限"，而水位只有成功落库才前进、落库又被配额挡住 → **当天封死**。2026-12-02 实测：头两轮在源侧发布前用光配额，2,701 只（48% 市场）qfq 停在 12-01 达 5 小时，而更新报 `success`、外部守护 8/8 OK。现在尝试记录带 `at` 时间戳，配额用尽后再看 `price_qfq_catchup_cooldown_minutes`(60)：过期就放行，无 `at` 的历史记录按过期处理 | `reports/202` §1；`app/core/update_parts/prices_step.py` |
| D51 | ⚠️ **等子进程必须有上限，锁绝不能包住 wait()。** 原 `process.wait()` 无 timeout 且被 `_auto_update_spawn_lock` 整个包住：子进程挂死 → 调度器永久失效、`_auto_update_child_active` 永久 True、**全程零日志**。现在心跳 120s 一行（已运行/上限），超 9000s 强杀（returncode=-9），`_active` 在 finally 复位，锁只包 Popen；外部守护加 `child-stall`（更新锁属主活着 + 子进程日志 mtime >25min 不动 = FAIL） | `reports/202` §2；`app/web/main.py`、`scripts/watch_service.py` |
| D52 | ⚠️ **`async def` 路由里不许有同步 DB 调用。** 全仓无 DuckDB statement timeout；`_ttl_cache` 在 per-key 锁内跑 factory，`index_dashboard` 7 条 + `etf_strategy` 9 条 + `main.py` 4 条曾是 `async def` → 冷缓存/撞写锁时事件循环被占死，`/api/health` 一起超时（"全站假死"）。已全部改 `def`（FastAPI 丢线程池），并用 **AST 扫描式规则**（无 await + 命中 DB 调用即失败，白名单空）钉死 | `reports/202` §3；`tests/regression/test_no_blocking_endpoints.py` |
| D53 | **`content_epoch.bump()` 不许在 `.duckdb.write.lock` 块内。** 它内部是 SQLite `BEGIN IMMEDIATE`(5s)，与 `exclusive_update → write_connection` 反向路径构成有界环（偶发 5s 卡顿 + 假失败）。移到锁释放后、成功提交后推进一次；失败只 WARNING（fail-open） | `reports/202` §4；`app/core/storage/duckdb_store.py` |
| D54 | ⚠️ **噪音过滤器要按"真实文案"验证，别按记忆写正则。** pandas 2.3.3 抛的是 `"\nA value is trying to be set on a copy of a slice from a DataFrame."` —— 开头有换行、措辞是 "trying to be"，旧的 `"A value is being set…"` 前缀匹配**从未命中**（实测 87% 的 stderr 都是它）。现在 `r"\s*A value is (?:being|trying to be) set on a copy of a slice"` + 三条过滤器叠加，仍不 import pandas。**同理：耗时拆解不许把"各线程累加"当墙钟**，百分比必须以总时长为分母并显式标注重叠（D47 的姊妹条） | `reports/202` §5；`app/core/log_setup.py`、`app/core/adapters/base.py`、`prices_step._format_phase_breakdown` |

## 59. 2026-12-02 本机"每 ~10 分钟闪一个黑框"的定位与处置（与看板无关）

> 用户反馈"一直有个类似终端的窗口时不时弹出来"。排查结论：**不是价值看板**，是 AI 工具自带的
> `bsk`（Tencent BrowserSkill）守护进程在自我重启。

| 项 | 事实 |
|---|---|
| 是什么 | `bsk.exe` = `browser-skill — drive your browser from AI agents` v0.5.0（24.6 MB Rust 二进制，无签名/无版本信息），给 AI agent 提供浏览器自动化（open/sync/step/plan/recipe/MCP），本地 WS `127.0.0.1:52800` + 命名管道 |
| 谁装的 | DeepSeek Harness（`~/.bsk/dsh-starts/`、`daemon.json.host_managed = true`、`bsk install-skill`） |
| 自启方式 | 计划任务 **`BrowserSkill bsk daemon`**（登录触发）→ `wscript.exe ~/.bsk/bsk-daemon-hidden.vbs` → 死循环 `WshShell.Run("bsk.exe daemon start --foreground", 0, True)` |
| 为什么闪 | bsk **空闲 600 秒自退**（daemon.log: `daemon exceeded idle threshold; exiting`），VBS 5 秒后重启 → **每 ~10 分钟一个新进程**；而 `Run(cmd, 0)` 是 `CREATE_NEW_CONSOLE + SW_HIDE` —— 控制台窗口**先创建再隐藏**，于是闪一下 |
| 实测证据 | 静默 12 分钟（主控不发任何命令）只出现 1 个新 conhost：`20:28:06 conhost pid=182332 parent=bsk.exe`，与 daemon.log 的 `Windows daemon process started` 一一对应 |

**已做的处置（保留功能、去掉窗口）**：把该任务的**动作**从 `wscript.exe + VBS` 换成
`~/.bsk/bsk-daemon-nowindow.exe`（自编译的 6 KB winexe：`/target:winexe` + `ProcessStartInfo.CreateNoWindow = true`，
自身无控制台、子进程 `CREATE_NO_WINDOW`，仍保留 5s/30s 重启退避与输出落 `~/.bsk/launcher.log`）。
源码在 `~/.bsk/bsk-daemon-nowindow.cs`，原 VBS **保留未删**。

回滚（恢复官方行为）：`Set-ScheduledTask -TaskName "BrowserSkill bsk daemon" -Action (New-ScheduledTaskAction -Execute wscript.exe -ArgumentList '"%USERPROFILE%\.bsk\bsk-daemon-hidden.vbs"')`
彻底关掉（不用浏览器自动化时）：`Disable-ScheduledTask -TaskName "BrowserSkill bsk daemon"; Stop-ScheduledTask -TaskName "BrowserSkill bsk daemon"; & "$env:USERPROFILE\.local\bin\bsk.exe" daemon stop`

⚠️ 注意：该任务由 DeepSeek Harness 托管（`host_managed`），**Harness 升级或重装可能把动作改回 VBS**；再出现闪框时按本条重做即可。
⚠️ 另一类闪框来自 **Harness 自己**：它每执行一条命令就 `spawn pwsh.exe`（不带 `CREATE_NO_WINDOW`），
在它干活期间必然会闪——那是 Agent 工具侧行为，与本仓库无关，也不在本文处置范围内。

## 60. 2026-12-02 "时不时弹一个终端窗口"的最终根因与处置（`reports/203`）

> 用户："现在还有不时的弹窗……**之前是没有的**"。25ms 窗口枚举采样抓到真凭实据：是我们自己的守护计划任务。

| # | 约束 | 依据 |
|---|---|---|
| D55 | ⚠️ **`pythonw.exe` 这个名字不代表"无窗口"。** uv 生成的 venv 里 `pythonw.exe` 与 `python.exe` 是**同一个 47,104 字节的控制台子系统 trampoline**（sha256 相同）。而本机**默认终端应用是 Windows Terminal** → 计划任务每 5 分钟跑一次就弹一个**可见的 "Terminal" 窗口**。实测：`21:06:11 / 21:11:11 / 21:16:11 / 21:21:11 / 21:26:11` 各一个 `CASCADIA_HOSTING_WINDOW_CLASS title='Terminal'` + `PseudoConsoleWindow`（属主 pythonw）。**要真正无窗口，启动器必须是 GUI 子系统（`csc /target:winexe`），子进程再 `CreateNoWindow` 或 `DETACHED_PROCESS`** | `reports/203` §0/§2.1；`scripts/watchdog_launcher.cs` |
| D56 | **守护脚本不许起子进程。** `netstat -ano` / `tasklist` 在"默认终端 = Windows Terminal"的机器上同样可能被接成可见窗口。现在端口→PID 用 `GetExtendedTcpTable(TCP_TABLE_OWNER_PID_LISTENER)`、PID 存活用 `OpenProcess + GetExitCodeProcess`，纯 ctypes、零子进程（只剩 `--fix` 的可选重启路径） | `reports/203` §2.2；`scripts/watch_service.py` |
| D57 | **`CREATE_NO_WINDOW` ≠ "没有控制台"。** 它只是"分配控制台但不显示窗口"；在被 WT 接管的机器上，系统仍可能为它拉一个可见 Terminal。子进程 stdio 已重定向时，应直接用 **`DETACHED_PROCESS`**（完全不分配控制台）。更新子进程（`run_auto_update_child`）已改 | `reports/203` §2.3；`app/web/main.py` |
| D58 | **排查"闪窗"只能用窗口枚举，不能用进程表。** `conhost.exe` 存在 ≠ 窗口可见（`CREATE_NO_WINDOW` 也建 conhost）；`Get-Process conhost` 的 `MainWindowHandle` 恒为 0。正确做法：`EnumWindows` + `IsWindowVisible` + `GetAncestor(GA_ROOT)`，**先用已知可见窗口自检**，再以 ≤50ms 采样记录"新出现的可见顶层窗口"（含 class/title/pid/exe） | `reports/203` §1 |

## 61. 2026-12-04 子进程"多开一个终端窗口"：venv trampoline 与控制台分配（`reports/203` §6）

| # | 约束 | 依据 |
|---|---|---|
| D59 | ⚠️ **`.venv\Scripts\python.exe` 是 trampoline，用它起子进程会多开控制台。** uv 生成的存根只有 47 KB，它会再用 `CREATE_NEW_CONSOLE` 拉起真正的解释器 —— 所以给存根加 `DETACHED_PROCESS` **没用**（存根自己没控制台，re-exec 出来的真解释器有，conhost 数 = 1）。要真正无控制台，必须用 **`sys._base_executable`** 并显式补 `VIRTUAL_ENV` + `PYTHONPATH=<venv>\Lib\site-packages`（实测可正常 import duckdb/pydantic/app，DETACHED 下 conhost = 0） | `reports/203` §6；`app/web/main.py::_update_child_interpreter` |
| D60 | **父进程没有控制台时，控制台子进程会拿到"新分配"的控制台。** `path_policy.shared_data_roots()` 的 `git rev-parse` 就是受害者：更新子进程（DETACHED，无控制台）一 spawn git，Windows 就给 git 分配控制台 → 默认终端是 Windows Terminal → 可见窗口。**`app/` 下每一处 `subprocess.run/Popen` 都必须显式带 `creationflags`**（AST 规则 `test_all_subprocess_spawns_suppress_console` 已钉死） | `reports/203` §6；`app/core/storage/path_policy.py` |
| D61 | 排查这类问题的**唯一可靠观测**是 `EnumWindows + IsWindowVisible + GetAncestor(GA_ROOT)` 的 25ms 采样（先拿已知可见窗口自检）；`conhost.exe` 数量、`MainWindowHandle` 都会骗人。看到 `CASCADIA_HOSTING_WINDOW_CLASS title='Terminal'` + `PseudoConsoleWindow` 时，**后者记录的进程就是控制台的所有者**（实测抓到过 `pythonw` 与 `git` 两种） | `reports/203` §1/§6；`.planning/window-events-*.log` |

## 62. 2026-12-04 进程池 worker 弹窗：无控制台父进程 + 默认 flags = 一批终端窗口（`reports/206`）

| # | 约束 | 依据 |
|---|---|---|
| D62 | ⚠️ **`ProcessPoolExecutor` 的 worker 会各自拿到一个新控制台。** Windows 的 spawn 走 `_winapi.CreateProcess(..., creationflags=0, ...)`，而更新子进程是 DETACHED（无控制台）→ 每个 worker 被**新分配**一个控制台 → 默认终端是 Windows Terminal → **一个 worker 一个可见 Terminal 窗口**（实测 12 worker 的统计域重建 = 一次弹十几个）。修法：`app/core/statistics.py::spawn_workers_without_console()` 临时给 spawn 的 `CreateProcess` 按位或 `CREATE_NO_WINDOW`，用完还原（实测 6 worker：补丁前 6 个窗口 → 补丁后 0） | `reports/206` §0/§3 |
| D63 | **"无控制台父进程"会放大一切默认 spawn。** 该父进程下任何以默认 flags 起的控制台子进程（`git`、进程池 worker、`netstat`…）都会拿到新控制台 → 可见窗口。故：`app/` 里所有 `subprocess.run/Popen` 必须显式带 `creationflags`（AST 规则已钉）；`multiprocessing` 这条没有该参数，只能用受控补丁 | `reports/206` §5；`tests/regression/test_no_unbounded_waits.py` |

## 54-b. 2026-11-26 二次意见：80 个独立重跑验证「读 .md 归类」有没有偏差 —— 顺带抓出术语表 V1 判据的规格 bug

> 背景：`reports/195` 的 13 家定类是把每份大师 `.md` 重读一遍得出的，属「重新归类已有的思考」而非「重新思考」。用户要求做真正的二次意见。做法：11 家 × 8 位 = 88 个独立重跑，**只读原始 `PACK.txt`，任务书明令「⛔ 绝对禁止读 `masters/` 下任何文件」**。结果 **88/88 全部成功**（零失败）。

| # | 约束 | 依据 |
|---|---|---|
| I-NOANCHOR | ⚠️ **「二次意见」必须是禁读版。** 让 Agent「回填」自己写过的文件，得到的是**归属校验**，不是**独立复算**——两者不能混为一谈。规则：做二次意见时任务书必须写明「禁止读 `masters/` 目录，读了即作废」，并提供原始数据包而非摘要。本轮 80 个重跑的验证力来自这一点：**大秦 T1 中位 3.475 与审计完全一致（零差异）**、**宇通 T1 中位 24.75 独立收敛到核验官的 24.00（而非报告的 26.75）**、**公牛 V2×2/V3×6 完全一致** | `reports/206` §2 |
| I-V1RULE | ⚠️ **术语表 v1 的 V1 可复核判据方向写反了，已升 v1.1。** v1 写「首档 **≤** 现价 × 1.03」——这个条件太松：东鹏现价 108.78、首档 85（低 22%），按原判据 `85 ≤ 112` 成立会被判 V1，但该大师明明说「现价不买，等跌到 85」。**v1.1 正确判据：首档 ≥ 现价 × 0.97**（首档在现价 −3% 以内或以上）。发现方式：80 个重跑里 8 位大师全按「现价这一笔做不做」自报类别，与按原判据的机械判定系统性打架，核验后确认**是判据的错不是大师的错**。影响范围：104 格定类是逐份读原文判的，**不受此 bug 影响**；但任何后续公式化自动归类必须用 v1.1 | `docs/runbooks/verdict-taxonomy.md` §六；`reports/206` §4 |
| I-AHPACK | ⚠️ **A/H 公司做「H 股优先」判断前，必须先确认 PACK 里的 H 行情是当日的、且 A/H 两条腿的判据没混用。** **2026-12-04 复审更正**：此前写「二次意见的 PACK 缺 A/H」是**错的**——PACK 里有 A/H 行，大师原文直接引用了「PACK 的 A/H 表：H 股 54.25×0.856」。真实问题是 **`hk_price_daily` 停更（停在 11-13 而 A 股已到 12-04）**，加上两次分析用了不同的价格基准（审计用 H 99.45 / 二次用 A 108.78），导致「V1×7 → V1×0」被误读成数据缺口。**已修**：`hk_prices` 已接进 26 步日常更新，H 行情随 A 股每日更新；判据必须写明是**按 A 腿还是 H 腿**。补数据后：东鹏 H 95.20 → **V1×8**；福耀 H 49.84 → **V1×5 / V2×3**（与审计逐人吻合） | `reports/206` §7、`reports/207`、`docs/evidence/review-204-206-2026-12-04.md` |
| I-TERMINAL | **有硬性到期日的资产（土地使用权、特许经营权），缺剩余年限就等于没有内在价值。** 国贸：二次意见 **8/8 全部**在内在价值一栏写「PACK 缺土地使用权剩余年限明细，不编造」；宁沪：**5/8** 写「缺特许经营权剩余年限，无法给单一数值」。这**独立复现**了 `reports/195` 认定的核心问题——192 原报告把「李录的七情景年金」当成核验官成果，而核验官自己说的是「SOTP 无法做」。规则：此类公司**必须先取到到期日/剩余年限，才能出买点**；取不到就一律 V3，不许用永续模型 | `reports/206` §3.1、§3.2 |
| I-CONSERV | **二次意见整体比审计更保守（**剔除 183/184 两格后为 6/9 家**，T1 中位低 3%–8%），方向是「审计略偏乐观」而非「审计偏保守」。** 这意味着：**用审计结论做买入决策时，实际安全边际比报告写的还要小一点。** 唯一大幅反向的是宁沪（+30.9%），但那是区间宽度之争（剩余年限未知 → 条件区间拉宽），不是估值方法之争。规则：**引审计买点时，向下取整而不是向上** | `reports/206` §1 |
| I-GRABCHECK | **`grab.py` 不是每家公司都输出财务数据。** 东鹏的 `grab.py` 是纯网页搜索脚本（抓市占率），跑出来只有 4KB、不含任何财务。补救办法：另写通用脚本 `scripts/analysis/pack_db.py <code>` 输出标准财务包再拼接。规则：**跑二次意见前先看 `PACK.txt` 大小，低于 15KB 就要怀疑缺财务数据**（正常 23–49KB） | `reports/206` §5 |

## 55-b. 2026-12-04 A/H 溢价必须分解：股息税 25pp 是盈亏线，最大折价来自正在缩水的资产

> 用户质疑：「你有没有考虑到港股的低流动性、手续费，有没有思考过溢价的原因——现在你不就像是因为股息率高而买股票，却不思考是不是因为公司垃圾导致市值过低。」**这个质疑成立，且我原来的「H 优先」结论对 3 家是错的。**

| # | 约束 | 依据 |
|---|---|---|
| I-AHTAX | ⚠️ **港股通个人 H 股股息红利按 20% 代扣，A 股持股 >1 年免征。数学上 25% 溢价恰好让税后股息率相等**（`1.25 × 0.8 = 1.00`）。**任何「H 折价所以买 H」的结论，必须先过这一关**：溢价 <25% 时，**A 的税后股息率反而更高**。实测 7 家：>25% 的 4 家（宁沪 61.6 / 神华 52.2 / 东鹏 37.0 / 福耀 29.0）H 税后占优；**<25% 的 3 家（海螺 19.1 / 紫金 15.1 / 美的 8.75）A 反而占优 4.7% / 7.9% / 13.0%**——`reports/206 §7.3` 的「凡 H 股优先的结论，H 的相对吸引力都在增强」这句话错了，已撤回 3 家 | `reports/207` §1、§4 |
| I-AHTRAP | ⚠️ **~~溢价最高 = 营收下滑最快 = 衰减定价~~ —— 2026-12-04 独立复审已撤回**（Spearman ρ=+0.357、n=7、p=0.444；宁沪的 −12.54% 是**建造期收入**会计科目，通行费实为 +0.28%；神华净利率反而 +1.5pp；东鹏营收 +31.8% 却排溢价第 3）。保留为**待验证假设**，不得作为结论使用。 宁沪溢价 **+61.6%** 而营收 **−12.54%**（2024→2025）；神华溢价 **+52.2%** 而营收 **−13.21%**。两家都远超 25pp 的税收盈亏线，剩下的 27–37pp 是**两地投资者对「这门生意在缩水」的定价分歧**。反向证据：基本面最好的东鹏（+31.8%）、福耀（+16.7%）溢价 +37%/+29% 大部分能被税 + 流动性解释。规则：**看到大折价先问「这个资产是不是在衰减」，而不是「是不是被错杀」** | `reports/207` §3 |
| I-AHLIQ | ⚠️ **H 股流动性可以差 1.3 到 24 倍，这不是可忽略的摩擦。** 实测 A/H 日成交额倍数：**东鹏 28.0×（H 仅约 2,200 万元人民币/日，币种统一后）**、福耀 5.9×、海螺 5.3×、宁沪 4.7×、紫金 4.6×、美的 2.8×、**神华 1.6×**。两条推论：①**东鹏 H 一笔 500 万买单就能推动价格**，大额进出会砸盘；②**神华 A/H 流动性接近（1.3×），所以它的 52% 溢价不能用流动性解释**——必须归因到税 + 资产衰减风险 | `reports/207` §2.2 |
| I-AHCOST | **港股通往返成本比 A 股贵 0.20–0.40pp**（印花税 0.10% 双边 vs 0.05% 单边、交易征费 0.0027%、交易费 0.00565%、结算费 0.002%、汇兑 0.05–0.10%/次）。**以税后优势 3%（福耀那一档）计，需 1.5–6.4 年回本。持有期短于一年的，换 H 基本无意义。** 另有未量化的**汇率风险**：HKD 挂钩 USD，持 H = 承担人民币兑美元波动；人民币升值 5% 足以吃掉福耀 3.2% 与东鹏 9.6% 的税后优势 | `reports/207` §2.3、§5 |
| I-DPS12M | ⚠️ **股息率必须用「近 12 个月所有派息求和」，不能取最后一笔。** 神华 2026 有 0.98 中期 + 1.03 末期，只取最后一笔会把股息率算成 **1.97%**，实际 **4.05%——低估 51%**。这是 `indicator_snapshot.dps` 的已知缺陷（只捕获最后一次分红事件）。**2026-12-04 复审补充两条**：① `hk_dividends` 会漏掉只在 A 股除息的派息（福耀 2026-09-24 派 1.00 港表就没有），**必须与 A 股 `dividends` 表勾稽取并集**（福耀真值 2.20，不是 1.20）；② **送转必须复权**（东鹏 2026-05-05 是「10 转 3 + 派 2.50」，正确 TTM DPS = 2.50/1.3 + 3.00 = **4.923**，不是 5.50） | `reports/207` §2.1 |
| I-COVIDBASE | ⚠️ **2020 年不可作 CAGR 基年。** 2020 有疫情免收通行费/停产，基数被人为压低，会造出假增长：**宁沪若用 2020 作基年得出 20.36%/年，而 2024→2025 实际是 232.0 → 202.9 = −12.5%**。规则：**CAGR 基年用 2021 起，且必须同时给「最新一年同比」**——只看多年 CAGR 会漏掉最近的反转 | `reports/207` §3.1、§6 |

## 63. 2026-12-16 回测数据地基：PIT / 财务回修 / 历史证券（`reports/211`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-PIT-01 | **回测必须区分「当时可见哪一期」与「当时看见的数值」。** 当前 `point_in_time.py` 与 research `as-reported` 只做前者，三表仍是一期一行、数值恒 `latest_restated`。不可宣称已经持有首次披露版本；回测必须走单独的、经过 `pit_certified` 认证的版本查询 | `point_in_time.py:34-36,163-168`；`research.py:83-88`；`reports/211` §2.1 |
| D-PIT-02 | **CSMAR 原始 DTA 的元数据已经导入，但数值版本仍然不完整。** `industry_history` / `report_metadata` 已存在；对本地 `FS_Comins.dta` 全量读取版本相关列，没有发现同股票同报告期重复行，因此它不能独力恢复历史首次值。禁止把当前行反向伪造成 Original，或用今天 IfCorrect 反删过去样本 | `docs/evidence/evidence-csmar-version-source-2026-12-16.json#csmar_income.version_shape`；`reports/211` §2.1 |
| D-PIT-03 | **旧快照入库时间不是公开时间；原公告日与更正披露日不能同列混用。** `declare_date` 曾被普通年报公告日回填，解析多次更正时又只保留最早日。新增版本须分别存 source `available_at`、系统 `ingested_at`、原公告/更正事件和 `previous_version_id`；无法证明公开时间的旧数标 `legacy_unknown_vintage` | `repair_data_defects.py:153-172`；`industry_history.py:303-394`；`reports/211` §3.2 |
| D-UNIVERSE-01 | **只做当前股票列表的历史回测会产生幸存者偏差。** 当前非上市证券普遍有财务、没有 raw 行情；ST/停牌又只是当前字段。回测前必须有全历史证券、上市/退市日期、历史状态与退市结算，并实际验收“当时入选后来退市”的组合 | `docs/evidence/evidence-backtest-data-readiness-2026-12-16.json#universe.nonlisted_history_overlap`；`reports/211` §2.3 |
| D-IDENTITY-01 | **裸 `stock_code` 不能标识全部金融资产。** raw 价格中的 000001/000905 最新行与当前股票匹配，不能用行数证明上证/中证指数可用。扩展指数/ETF/港股前采用永久 `instrument_id + instrument_type + exchange`；`reports/209` §11.1 的按裸代码推断基准存在属于范围性更正 | `docs/evidence/evidence-backtest-data-readiness-2026-12-16.json#universe.index_stock_code_identity`；`reports/211` §8 |
| D-RETURN-01 | **qfq 表不得用于真实下单和 raw-price 市值事实。** 真实库仍有负 qfq 价格；收益从 raw OHLC + 公司行动 + 退市结算构造，滑点/涨跌停/停牌另行建模，不能因为没有独立 hfq 因子列就用负价表顶替 | `docs/evidence/evidence-backtest-data-readiness-2026-12-16.json#price_daily_qfq.quality`；`reports/211` §2.3 |
| D-INDUSTRY-01 | **行业表是历史原料，不是已完成的动态 PIT 分类。** CSMAR 的 `effective_date` 是报告期，CSRC 口径已停止更新；筛选排名仍使用当前 `stock_meta.csrc_l1/l2`。新版须分离业务生效期、报告观察期与市场可知期，先裁决 2023 后分类体系再接历史行业回测 | `industry_history.py:15-24,236-247`；`engine.py:1295-1328,1361-1370`；`reports/211` §2.4 |

## 64. 2026-12-16 第二轮深挖：原始恢复、字段版本、行业与收益（`reports/212`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-ARCHIVE-01 | **主库空 payload 不等于外置原文不存在；hash可重放不等于PIT已证明。** 三表各有一批外部 Parquet 原始字节哈希一致，但每表仍有大量未覆盖hash。恢复检查按source+data_type分批，payload SHA256在库内算，不把BLOB物化进Python。fetch_time只代表系统抓取，决不可当公开时间 | `docs/evidence/evidence-archive-recovery-recheck-2026-12-16.json`；`reports/212` §2–3 |
| D-WRITING-01 | **财务版本捕获必须含稀疏字段更新与显式置空。** Sina TEMP TABLE合并和监管补采直接UPDATE都真实存在，近期raw_data又可能只是规范化键值。新增版本不能只钩通用upsert或只存整行终值，要存patch、投影、标准化/清洗原因，且覆盖现金流补充域与补采字段 | `update.py:3471-3559`；`supplement.py:2567-2611`；`evidence-backtest-payload-contract-2026-12-16.json`；`reports/212` §3 |
| D-INDUSTRY-02 | **CSMAR 协会行业分类 Indcd1 不得继续忽略，但也不能直接改名续接证监会。** 原始文件2023后可由Indcd1延伸，且重叠期存在新旧代码多映射；导入须带taxonomy/version、原码原名和映射证据。CNINFO目前一股一条记录，不能当成多版本变更日历 | `FI_T1[DES][dta].txt:5-9`；`docs/evidence/evidence-industry-taxonomy-2026-12-16.json`、`evidence-csrc-date-observations-2026-12-16.json` |
| D-ACTION-01 | **总回报不能只读dividends。** 该表rights_issue全空，xdxr却有非零配股比例/配股价；现金单位又有每股与每十股匹配，送转大多数对账但并非全闭合。回测事件须存source_unit/raw/normalized与来源、日期、事件状态，不得全列盲乘一个固定系数 | `docs/evidence/evidence-corporate-action-readiness-2026-12-16.json`；`reports/212` §7 |
| D-RATE-01 | **AA曲线是平均市值法到期收益率，不是指数点位，也不是企业真实借款成本。** 可作行业/组合债务成本代理候选；须source+curve_name+期限白名单，披露3–5年指数与国债期限近似及缺期状态。曲线日期真实名为curve_date。beta短历史或其他利率别名仍不足构造完整逐企业历史WACC | `scripts/fetch_credit_spread_aa.py:1-20,45-85`；`docs/evidence/evidence-wacc-rate-candidates-2026-12-16.json`；`reports/212` §6 |

## 65. 2026-12-16 外部工具与数据源：AlphaPilot / Tushare / BaoStock（`reports/212` 附录）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-VENDOR-AUTH | **外部数据“可下载/免费”不等于长期本地保存、复制和再分发授权。** AlphaPilot 的正确拼写 `alphapilot.tech` 可访问，但用户原拼写 `alphapliot.tech` DNS失败；其官方Agent需要浏览器登录，条款另限个人/内部业务及未经许可的复制/自动抓取，第三方源条款仍独立适用。没有明确许可时只能公开资料调研，不绕过认证、不爬全量数据 | [Alpha Agent设置](https://alphapilot.tech/zh-CN/agent-setup)、[Terms](https://alphapilot.tech/zh-CN/terms)；`docs/evidence/evidence-alphapliot-tool-review-2026-12-16.json` |
| D-VENDOR-FACT | **Alpha的逐披露值+公告+日期是候选数据形状，不是已验证的财务版本或PIT。** 它的A股页面还声称含退市行情/披露日/分红送转/指数成分，北交所、总回报、下载方式、权限与实际前值到更正值尚未实测。不得把页面样本、日频TTM或AI回测直接当作认证完成 | [Alpha数据页](https://alphapilot.tech/zh-CN/data)；`reports/212` §12–16；`docs/evidence/evidence-alphapliot-tool-review-2026-12-16.json#alpha.a_share_disclosure_shape` |
| D-TS-PIT | **Tushare三表的report_type含调整前源保留，但公开页不证明全历史覆盖。** income/balancesheet需结合 `end_date/report_type/comp_type/ann_date/f_ann_date` 与原始hash验收，不按 `update_flag` 排版本；fina_indicator 缺 f_ann_date/report_type，不能照搬三表规则。若正规账号样本拿不到调整前数字，则降级为另行补证，不全量采购 | [income](https://tushare.pro/document/2?doc_id=33)、[balancesheet](https://tushare.pro/document/2?doc_id=36)、[fina_indicator](https://tushare.pro/document/2?doc_id=79) |
| D-TS-MARKET | **停复牌、涨跌停、行业成员、指数价格必须分域。** `suspend_d` 有连续停复牌日期/部分时段，`stk_limit` 才接近逐日上下限；`limit_list_d`是有不含ST统计的事件表；`index_member_all`有纳入剔除日期但不当然等于公告可知时间；`index_weight`是月末而非每日。基本面、价格、交易限制、分类与总回报都需各自证据 | [suspend_d](https://tushare.pro/document/2?doc_id=214)、[stk_limit](https://tushare.pro/document/2?doc_id=183)、[index_member_all](https://tushare.pro/document/2?doc_id=335)、[index_weight](https://tushare.pro/document/2?doc_id=96) |
| D-TS-CALENDAR | **预计披露日绝不可当公开日。** `disclosure_date` 分列 `pre_date/actual_date/modify_date/ann_date`；入库需保存各自语义和证据，预测和修正字段不与三表f_ann_date混用。BaoStock本轮没有足够官方正文证明历史财务版本、outDate/tradeStatus细节，不能凭记忆标成已验证 | [财报披露日](https://tushare.pro/document/2?doc_id=162)、[BaoStock PyPI](https://pypi.org/project/baostock/)；`reports/212` §14 |

## 66. 2026-12-17 免费真实取数与字段级更正实证（`reports/213`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-ALPHA-LIVE | **AlphaPilot已用已有登录账户的免费查询证明了一份真实更正版本对。** 本例通过其内建AI读取cn financials，按股票/报告期输出`symbol/item/start/end/value/announcement/announced`；源回答表明实际调用年份财务原文表，不是网页DEMO。当前只证明这笔取数，不代表全历史均完备、匿名公开接口已上线或所有用途的导出许可已确认 | `docs/evidence/evidence-alpha-live-correction-2026-12-17.json#alpha_real_correction_versions`；[Alpha数据页](https://alphapilot.tech/zh-CN/data) |
| D-FIELD-VERSION | **财务事实必须至少按“股票+报告期+字段+公告”留版本，旧值不可在维修时抹掉。** 本期 Alpha 的原公告与后续更正实际不同，本库相同字段仍为原值且公告日期为空；其他科目仍为原公告值，不能用整期覆盖把全部科目伪作新公告发布 | 同一证据 `#local_before_vs_corrected`；`reports/213` §2–3 |
| D-UPDATE-FIX | **追查更新问题时必须沿“公告→源返回→字段→版本→投影”查，不可仅怪表名。** 该次更正对应的source_audit只看到原值匹配批次，没有新值批次；下一步要核实实际源返回与映射，而不能把公告登记存在当作财务修正已生效 | 同一证据 `#local_audit_before_corrected`；`reports/213` §2C、§3.3 |
| D-CLEANING-ORDER | **清洗不是看见不完美的数据就删。** 保留原公告和更正规值，将现有视图作为按字段得到的最新投影，以隔离导入/幂等/时点回归为顺序；历史证券、无效复权记录和原始公告不可因“整理数据库”直接删除。先证源并提供正确映射，再改正式表 | `reports/213` §3–4；`reports/211`、`reports/212`（P0基础与版本约束） |

## 67. 2026-12-18 回测数据入库与长期回测交付（`reports/214`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-BACKTEST-SCHEMA | **正式库新增隔离 `backtest` schema**（11 表 + `dataset_manifest`；23,304,194 行来自 staging `backtest-staging-supplemented-baostock-actions-sina6-terminals`，`schema_version=backtest-schema-v1`，`imported_at=2026-12-18T13:45:09Z`）。旧 `main` 89 对象（70 表+19 视图）未动、SQLite 未动；`scripts/import_backtest_db.py --verify-only` PASS。**只允许经该导入器（唯一写者）写 `backtest`**；`--replace` 只重建 `backtest` 内对象（会 drop 未来额外 backtest 表，先协调）。`--verify-only` 对旧 main 指纹是严格校验：以后 main 合法变更会让 verify 报 `old_tables_unchanged`、普通 import 要求 `--replace`，须按 report/脚本说明处理，不能绕过 | `docs/evidence/evidence-backtest-delivery-2026-12-18.json#facts.backtest_db_import`；`.planning/2026-12-18-backtest-delivery/db-import/NOTES.md`；`reports/214` §2 |
| D-BACKTEST-BACKUP | **写前整库备份在 `data/backup_accept/valuedashboard.PRE-BACKTEST-20261218.duckdb`**（30,917,275,648 B；sha256 `69411e0a577aa369c46dacd69901ed91f87851bee36997cb4e28f0dcb764f3af`，与写前原库 sha 一致）。回滚=关闭所有 DB 客户端后拷回覆盖。**保留期限未定：不得无登记删除**；后续确认稳定后再在 STATUS/本表登记清理。正式库 30,917,275,648→31,592,820,736 B（+0.63 GiB）；旧 main 指纹 `e83b41fd…` before==after | 同上；`db-import/backup-info.json`、`verify-result.json`；`reports/214` §2 |
| D-BACKTEST-SOURCE | **回测读正式库：`backtest run --source db --db-path <正式库>`**；默认 `--source staging` 兼容旧用法；`--staging-dir` 与 db 互斥。DB 读取器只读、`source_manifest` 标 `layout=backtest-duckdb`、`hash_verified=true`+`hash_verification_stage=import`（**不声称读时重算表 hash**）；worktree 无 `data/`，全量 DB run 必须显式传正式库路径（默认 `<仓库根>/data/valuedashboard.duckdb` 只在主仓成立） | `reports/214` §3；`.planning/2026-12-18-backtest-delivery/engine-db/README.md`；`reviews/review-data-final.md` |
| D-BACKTEST-GUARD | **财务版本 guard（T1/L）**：`first_disclosure_status='later_revision'` 且 `cninfo_report_period_mismatch is False` → 保留 revision 优先（已验证同期间更正）；True/None → 隔离回退 original/first（C4 certified 可恢复）；L 同样只认 verified mismatch=False later_revision；`not_applicable_later_version×restatement` 类真重述（600518 型）仍按 fail-safe 隔离保留待 C4。新增字段 `FinancialObservation.cninfo_report_period_mismatch` 进入 canonicalize → **旧 snapshot hash 不可复现**（old 3d3edc→baseline 44fc3da9→final 见 provenance）。已知残余：`original_confirmed×correction`（当前 0 行）、quarterly `first_observed_later_comparative`、`cninfo_unverified` fallback 未加门，披露不阻塞 | `reports/214` §4.0；`diff/guard_provenance.json`、`diff/guard_patch.diff`；`reviews/review-data-prelim.md` |
| D-BACKTEST-IND | **行业历史指标是研究用近似、非官方认证 PIT**：`scripts/industry_screen.py` 输出 target 2018–2024 ×19 行业×16 指标；taxonomy target 2018–2023=`csrc_2012`、target 2024=`capco_association`（断点，不可严格同比）；标签全 `certified=0`，L latest-restated **最新标签回填（非逐期 as-of 成员）**；ROIC/capex/fcf 用 `not_mapped` L-only 派生输入；ROIC 有效覆盖 ~20–29%（5y 15–21%）；**不得进回测/认证/alpha**、不称「可信行业面板/行业 ROIC 认证」。artifact 默认在 planning（gitignored），`--build` 从正式库重算（约 16min、峰值 ~18GB）；未写 `backtest.industry_panel_history`；**2026-12-29 更新：默认已改为 mode A 逐期 as-of 动态成员近似（L 仅历史对照），见 KB §68 / `reports/216`** | `reports/214` §6；`.planning/2026-12-18-backtest-delivery/industry/industry_history.json`（`not_covered`/`limitations`）；`reviews/review-result-*.md` |


## 68. 2026-12-29 行业历史面板升级为逐期 as-of 动态行业成员近似（`reports/216`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-IND-ASOF-DEFAULT | **`scripts/industry_screen.py` 默认口径已是 mode A（逐期 as-of 动态行业成员），不是 L latest-restated。** `--build` 默认 `--membership asof`；默认 artifact `.planning/2026-12-28-backtest-next/industry/industry_history_asof.json`（`mode=A`、`artifact_id=..._A_asof_uncertified_approx_db`）。旧 L artifact（`.planning/2026-12-18-backtest-delivery/industry/industry_history.json`）仅历史对照、不再默认读取；`--membership latest` 或 `--artifact <旧路径>` 仍可读。不要把 L 的 1,958 ok 或旧行业数值当当前面板（2026-12-29 更新：默认 artifact 改为 `.planning/2026-12-29-full-completion/industry/industry_history_asof.json`（25 指标，sha `fa4cf1c8…`）；见 §69 / `reports/217` §3） | `reports/216` §0–§2/§8；`docs/evidence/evidence-industry-asof-2026-12-29.json`；`.planning/2026-12-28-backtest-next/industry/` |
| D-IND-ASOF-SELECT | **A 的行业成员 = 每只股票在 as_of 取 `available_at <= as_of 15:00` 的最新可得逐期标签**（CSMAR Indcd 季末标签；`certified=False`/`pit_verified=False`；`allow_latest=False`；`effective_from/to` 沿用）→ 不再用最新标签回填历史。`available_at` 是法定披露截止/年报可见代理，标签可能滞后/回填，仍**未认证 PIT**；只能用于行业层面研究/筛选，`backtest_eligible=false`、verdict 恒 `PARTIAL`（`asof_uncertified_approximation`+`backtest_eligible=false`）。显式 `panel.cutoff` 晚于 as_of 15:00 会被拒 | `reports/216` §2/§3/§5；`app/core/backtest/industry_panel.py` mode A；`tests/regression/test_industry_asof_panel.py` |
| D-IND-ASOF-FIN | **A 的财务 = `l_descriptive` original-first + cutoff**：为取 separate `not_mapped` 派生账本（`interest_bearing_debt`/`capex`，否则 ROIC/capex/fcf 结构性全 null），`build_stock_metrics`/历史 `annual_period_financial_at` 传 `allow_latest=True`，但所有 obs（含 derived 行）仍过滤 `available_at <= cutoff`（不是 latest-restated）；`industry_as_of`/`total_shares_at` 保持 `allow_latest=False`；股本/估值按 as-of cutoff（历史年点用各年末 15:00 cutoff）。A warnings 含 `asof_uncertified_uses_not_mapped_derived_inputs`；derived 是非 PIT 账本、不能当 PIT 认证值。**不要为了 ROIC 非空而放开 P 或去掉 cutoff** | `reports/216` §2/§3；`app/core/backtest/industry_panel.py`；`tests/regression/test_industry_asof_panel.py`（derived cutoff 正/负例、真实库 000002 非空）；`.planning/2026-12-28-backtest-next/reviews/review-asof-engine.md` |
| D-IND-ASOF-COVER | **A 覆盖与 L 的对照是「成员+cutoff」效应、非同 snapshot 实验**：A 1,949/2,128 ok（91.59%）vs L 1,958/2,128（92.01%）；338 只次行业归属变化（2018 161/2019 120/2020 57；2021–2024 为 0）；904 指标格变化（2021–2024 成员 0 却仍 322 格变，来自 as-of cutoff 财务/股本）。A build 用 CLI 默认 `date_from=2014-04-02`（2703 交易日）而旧 L 当时为避内存收窄 `2014-12-24`（2523）→ snapshot hash 不同；不得当同 snapshot 严格对照。仍不作 alpha/行业优劣结论 | `reports/216` §3/§4；`docs/evidence/evidence-industry-asof-2026-12-29.json`；`.planning/2026-12-28-backtest-next/diff/diff_L_vs_A.{json,md}` |
| D-IND-ASOF-NOTCOVERED | **A 未覆盖仍 8 项**：行业个股 5/10 年收益中位/正收益比例、PE/PB 10 年日频分位、10 年龙头稳定/利润波动、全行业真实份额、TTM 对齐（dynamic as-of 成员已由 A 未认证近似覆盖、从 `not_covered` 移除）；taxonomy 在 as_of 2025（target 2024）从 csrc_2012 切 capco_association、不可严格跨年同比。A 仍研究用近似、非官方认证 PIT；`backtest.industry_panel_history` 未写正式库（2026-12-29 更新：已扩 25 指标并入库 `backtest.industry_panel_history`；仅剩 `whole_industry_market_share` 未覆盖；见 §69 / `reports/217` §3–§5/§8） | `reports/216` §5/§9；artifact `not_covered`/`limitations` |

## 69. 2026-12-29 未做项收口：25 指标行业面板 / 官方年报候选 / 退市证据 / 回测扩展 / 入库 / Web（`reports/217`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-IND-25 | **行业面板已扩为 25 指标（16 旧 + 9 新；A/L 计，P 仍 16）；默认 artifact 改为 `.planning/2026-12-29-full-completion/industry/industry_history_asof.json`（3,390,554 B，sha256 `fa4cf1c81888daa6c76e6a2d605d905b9f32ff659a0258b38631bcf8c2555832`，`mode=A`、`metric_count=25`）。** 覆盖 3,054/3,325 ok（91.85%），逐指标 ok/133：RET5 129、RET10 126、POS5 129、POS10 126、PE10 126、PB10 130、LEAD10 124、PVOL10 89、TTM 126；旧 16 指标 1,949/2,128。旧 16 指标与旧 A artifact 2,128 格逐格 **0 差异**；旧 16 指标 A artifact（2026-12-28 路径，sha `d37a99c0…`）与旧 L（2026-12-18 路径，sha `f9485f41…`）保留、`--artifact` 可读。`not_covered` 仅剩 `whole_industry_market_share`；limitations 17 条含幸存者偏差/窗口/TTM/日频/非 PIT 声明。默认 `--build` 的 `date_from = min_as_of − max(lookback,10)*366 − 30 天`（2018–2024→2009-03-29）。**10y 价格类指标需 10 年窗；显式晚窗 → null+`history_before_loaded_window`，不造数。** 仍非官方认证 PIT、不可回测、不构成 alpha | `reports/217` §3；`docs/evidence/evidence-industry-panel-25metrics-2026-12-29.json`；`panel-extra/HANDOFF.md`；`review-round2.md`（A PASS） |
| D-IND-SAME-SNAP | **同快照 A/L 严格对照**：新 L（同 `date_from=2009-03-29..2025-05-06`，`--membership latest`）artifact sha `d3887a04…`、3,276,847 B、ok 3,066/3,325；与 A 同 `snapshot 6fd8acac…`（非 None 假阳）。A vs L 25 指标 changed **1,483 = legacy16 904 + extra9 579**（extra9: RET10 46/RET5 46/POS10 49/POS5 46/LEAD10 7/PB10 129/PE10 125/vol10 78/TTM 53）；**2021–2024 19/19 行业成员相同（差异纯 cutoff/最新值）**；2018–2020 有 18/16/17 个行业成员不同（成员+cutoff 混合）。不变量：NEW_A vs OLD_A=0、NEW_L vs OLD_L=0、NEW_A vs OLD_L=904 | `reports/217` §4；`.planning/.../industry_latest/diff_A_vs_L_same_snapshot.{json,md}`；evidence 同前；`review-round2.md`（同快照 PASS） |
| D-IND-DB | **行业面板历史已入正式库（隔离新表）**：`backtest.industry_panel_history`（3,325 行=133 行×25 指标；每格一行的 value/NULL/null_reason/n_effective/n_total） + `backtest.industry_panel_manifest`（36 必需 key 元数据）。导入器 `scripts/import_industry_panel_history.py`：写前整库备份 `data/backup_accept/valuedashboard.PRE-INDUSTRY-PANEL-20261229-065612.duckdb` 31,592,820,736 B **sha `ba7c401474b0fa9517c6a7855088cc9320a581904404a8c9d0008aa4937f3924`**；持 `exclusive_update` 锁；只建自己两表；旧 main 89 对象指纹 `e83b41fd…` 不变；既有 backtest 对象不变；in-txn/post-verify PASS；`--verify-only` 17/17、cells 缺失/额外/重复/错配 0；导入 125.78s。**导入后 `import_backtest_db.py --verify-only` 仍 PASS（额外表 tolerated）**；`import_backtest_db --replace` 会 drop 整个 backtest schema 所有对象（含本两表及 candidate），不可混用；`verify-only` 严格：之后 main/legacy 变化需 `--replace` 刷新基线（强制备份）；普通同 artifact 再运行 `IDEMPOTENT_SKIP`，不同 artifact → CONFLICT exit3 需 `--replace`（只重建本两表） | `reports/217` §5；`docs/evidence/evidence-db-panel-history-2026-12-29.json`；`db-panel/formal-import.json`、`formal-verify.json` |
| D-OFFICIAL-CAND | **官方 2024 非金融年报候选账本：v3 独立复核 FAIL → v4 修复后复审 PASS（仅 non-certified candidate）；已入正式库 candidate 表（certified=false；C2/C3/C4 未做）。** 2024 沪深 A 年报 5,149 份/5,120 只/17.32GiB；非金融 4,999 只/5,028 份；目标池 5,481∩2024=5,120，361 只无 2024 年报。v3：29,994 行=4,999×6；4,978 ok/21 失败；非空 21,767/空 8,227；复核 FAIL：28 抽 24 对 4 错；扩扫 ~195 非空错/178 只（20 extra+170 lease+4 bond+1 short；160 未标旗）；688502 2 false NULL；page 0-based 文档错。**v4**：`ledger_2024_nonfin_v4.parquet` sha `7fe8b9c529a2c7681dcb6d2e7fd4b5e11427daf469c456c9967d109ee13ef624`；29,994 行；4,978 ok/21 fail；非空 **21,636**/空 8,358；certified=0；v3 195 错值→22 行修正非空（保留 flags/rmr，无 quarantine）+173 行 NULL（带 quarantine/values-above/split 类 flag+rmr）；190 quarantine 全 NULL；195/195 rmr=true、unflagged=0；已知错型语义扫描 extra-token 非空 0、lease 含递延收益 0、bond 含永续债/优先股 0、short 含交易性金融负债 0；quarantine 190 行、values_above flag 4 只/24 行（语义≥7 只）、split_label 23 只；36 known-case 断言过；page 1-based；失败 21 重分类（15 有叙述文本但 face 行不在 pdftotext/2 identity/2 残缺/2 partial）；7 只更新前入 c3_watch；extractor_v4 `official-fin-extractor-v4-2026-12-29` sha `93c866aa…`；自动一致性 21,636/21,636 仅作者侧自洽非正确性。**复审 PASS（仅 non-certified candidate）**：29,994=4,999×6 重复 0；非空 21,636/空 8,358；certified/value/time/version 全 false 行=0；旧 195 错值=22 修正非空+173 NULL（22 无 quarantine，173 带 quarantine；195 全 rmr，unflagged 0）；24 个值变更独立原文核对 **24/24 正确**；47 旧空→非空=45 flagged+2 unflagged（000898/600688 lease，均核正确）；page 全 54 样本行 1-based 正确；已知错型语义扫描全 0（values_above 漏取风险另列）；190 quarantine 全 NULL 且 rmr=true；**6 行 flagged False NULL**（603062 short 149,740,023.73 / due 795,847.86 / lease 1,234,148.02；605058 short 167,780,476.23；603895 due 82,989,761.43；600081 due 9,347,075.41；均带 quarantine/wrapped 或 extra_tokens_ambiguous 且 rmr=true；C1/C4/完整声明前须修）；5 旧非空→空 4 正确+600081 保守 False NULL；values_above ledger flag 4 只/24 行（300408,603557,603788,688502）但语义至少 7 只（+603062/605058/603895）；failures_v4 已重写含 classification（sha `f31ae6d7…`）、summary_v4 追加文档键（sha `35e963…`，核心值/行数未改）；300408 回归作者正确（lease 22,245,938.29；1,263,088.05 为预计负债）；C2/C3/C4 未做、无独立 C1 签字；不称认证/零 False NULL/完整。**已入库**：`backtest.official_financial_candidate`（69 列）：29,994 行 + `official_financial_candidate_manifest`；认证列全 false、C4 扩展列全 NULL；`official_financial` **未创建**（C4 loader 不得读 candidate）；写前备份 `valuedashboard.PRE-OFFICIAL-CANDIDATE-20261229-081015.duckdb` 31,592,820,736 B sha `f58e9c5bbc044af7cde120015af5e361c6404167e250eb2ae52588fa17443afd`；IMPORTED 354.39s（write 49.85s）；post-verify PASS；verify-only **22/22 PASS**；main 89 对象指纹 `e83b41fd…` 不变；既有 backtest 对象不变；导入后 `import_backtest_db --verify-only` PASS；导入器容忍并忽略 v4 额外 metadata 列 `c3_watch_update_before`（其他未知列仍拒） | `reports/217` §6；`docs/evidence/evidence-official-financial-2026-12-29.json`、`evidence-db-official-candidate-2026-12-29.json`；`official-fin/PHASE2B_FIX_REPORT.md`、`summary_2024_nonfin_v4.json`、`failures_2024_nonfin_v4.json`、`review-official-fin-v4.md`；`db-official/import-formal-v4.json`、`verify-formal-v4.json` |
| D-DELIST | **167 只退市结算缺口分类完成；维持 UNPROVABLE、不做末价、不改引擎、不重跑主 longhold。** 317 条=14 只/29 条已核实 no_cash（16 名单中 000982/002260 本 run 非退市）+147 只/279 条标题扫描强退无现金/换股/主动退市标题+6 只/9 条特殊（000780 swap 1 条；600705/601028/600213/600677/600680 cash 5 只/8 条）；unknown=0。新官方条款：600677 4.18 元/股、600680 6.74 元/股（A）、0.416 美元（B）；行权可选非自动。退市板块免费公开仅市场报价（3 只实测：300090→400089、000979→400071、000861→400251）非结算价；末价误记特殊案例（+206.72%/+94.74%/−10.42%/−1.40%）；政策模拟（entry 级非引擎重跑）：a 439/434、B 逐窗 2.515/2.580/3.039/3.813/3.648%；b-all 122/120、B 1.212/0.999/1.025/0.922/0.387%（2016/2018 仍>1%）；b-仅 no_cash 129、1.302/1.040/1.062/0.985/0.484%；再按 offer 5 条→124（2016 1.2124/2018 1.0253 仍>1%）；c15 B→210 全>1%、c30 B→186 全>1%；`no_walk_forward_split` 永久 PARTIAL。后续：逐份原文核 147 只→no_cash allowlist opt-in 模型→再修 2016/2018 非退市未证实；或退市板块残值专题 | `reports/217` §7；`docs/evidence/evidence-delist-settlement-2026-12-29.json`；`delist16/RECON.md`、`numbers.json`、`classification_149.*`、`policy_aggregates.json` |
| D-SHARE | **`whole_industry_market_share` 保持 not_covered/blocked**：免费官方只有《中国统计年鉴》2018–2024 按行业「规模以上工业企业」（≥2000万、仅采矿业/制造业/电力热力燃气及水生产供应 3/19 CSRC L1、GB/T、JPG；2026 年鉴 2025 数据 514,501 户/1,370,032.5 亿元）与普查年鉴 2018/2023「全部工业企业」（2023 4,235,568 户/1,523,817.3 亿元；2018 3,450,649 户/1,185,269.94 亿元；仅普查年、不含个体户/行政事业、GB/T）——不能构成 2018–2024 年度 19 CSRC L1 全行业分母；国家数据接口 403 WAF 未绕过；证监会列表仅分类无营收；Wind/CSMAR 付费未用。不做部分口径变体；CR3/CR5/HHI 维持上市公司披露营收代理并披露非全行业 | `reports/217` §8；`docs/evidence/evidence-whole-industry-share-source-check-2026-12-29.json`；`share/RECON.md` |
| D-BT-EXTRA | **回测扩展（opt-in，默认行为不变）**：`execution.transaction_costs`（佣金 0.00025 双边、过户 0.00001 双边、滑点 5bps 双边；印花税仅卖出 2016-01-01..2023-08-27 0.10%、2023-08-28 起 0.05%；buy_rate 0.00076；sell_rate 0.00176/0.00126；net=(1+gross)(1−buy)(1−sell)−1；good_outcome 用 net 对 gross 000300 TR=保守；**最低5元佣金未建模、过户历史分段/冲击/红利税/融资成本未建模** 披露；原 gross 键/median_return_* 不变，新增净键；U 不加成本、UNPROVABLE net/cost_rates=None）。`research.allow_uncertified_industry_scope=true`（联合筛选研究近似）：仅 flag+含 industry.* 时用 mode A as-of 面板；默认仍 PIT fail-closed；启用 audit `pit_only=false/backtest_eligible=false/latest_restated_used=false/industry_scope_mode=asof_uncertified_research`，warnings `UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY`，reason `uncertified_industry_panel_research_only`，verdict 强制最多 PARTIAL、OOS claimable=false；四维近似条件 `roic_nopat_median_5y>=0.15`、`profit_growth_volatility<=0.15`、`leader_top3_stability>=0.66`（≥2/3；0.67 曾误排 2/3，B-MF1 已改；文档更严 1.0 未用）、`fcf_to_net_profit>=0.80` + 个股 roe>=0.15/ocf>=0.8/debt<=0.6/margin>=0.10；formation 2016–2023（as_of 2016–2023/target 2015–2022/exit 2017–2024/csrc_2012）。10y 单 cohort 2016 holding 2500（2017–2020 exit 2027–2030 数据不可得，未定义）；消融 run_ablation=true（基线+4 子 run）。**生产 run**：`longhold_5y_costs` `bt-66ff073e2bb15892` PARTIAL（snapshot 21e65fa5；A/B/U/E 848/13606/66/2487；gross vs 基线 0 差异；net 14,015 全<gross；A 中位 gross 4.264%→net 4.053%；B −6.495%→−6.684%；density 40.625/40.502%、lift 1.205516；正收益 net A52.17%/B43.97%；腰斩 net B12.98%）；`longhold_10y` `bt-376b38e52165533e` PARTIAL（only 2016 cohort A115/B2227/U2/E500；entries 2342；PROVABLE 2155/UNPROVABLE 187=150 delist+29 partial+8 unresolved；A/B 比率 1.739%/8.307%；density 28.32/16.50%、median +8.23/−17.47%；退市 175/已结 8/未结 167/结算缺失 150；单 cohort 非独立）；joint_screen `bt-b2a58b8e99b839b8` PARTIAL（file 101,306,893 B sha `5d1949fd…`；snapshot `1d9f26ee…`；result `b2a58b8e…bee3`）；八 cohort 全 A=0 / B 26,614 / U 2 / E 4,368（逐窗 B 2344/2541/2901/3353/3379/3565/4049/4482）；reasons `uncertified_industry_panel_research_only`+`no_walk_forward_split`+`insufficient_sample`；audit `pit_only=false`/`backtest_eligible=false`/`latest_restated_used=false`/`industry_scope_mode=asof_uncertified_research`/`oos_claimable=false`；`uncertified_industry_scope` 块 enabled/mode/panel_mode A/pit_certified false/verdict_cap PARTIAL/alpha_claim false；复核 PASS，A=0 成立且非引擎 bug：四维阈值无行业交集（roic>=0.15 仅 target 2019 Q actual 0.15208；vol<=0.15 为 E/J/K，不交），2016/2017 另有 ROIC 5y 100% 不可评（早期债务/投资资本历史稀疏）且 vol<=0.15 通过 0 条；B 侧 density/median 仅描述（D-N3）；601360 industry_code None 仍入 B（D-N2）；本 run 价格窗 2015 起但规则只用旧 16 财务指标（D-N4）；不做看结果调阈值；ablation **首跑复核 FAIL（must-fix 1：event_study 消融递归漏传 6 个执行参数）→ 修 `17de7a2` + 继承回归测试（backtest 174 passed）→ 重跑 `bt-6126d1c6e7d2d439`，复核 PASS（must-fix 0；附录 F；独立重建 0 mismatch）**：file 40,607,260 B sha `b2b95cf9…`；snapshot `21e65fa5…`；result `6126d1c6…5f53`；5 窗全 PARTIAL；totals A848/B13606/U66/E2487；payload.ablation n_conditions=4、baseline 同无成本 longhold_5y（lift 1.203700942/density A 0.4107142857/B 0.4056821936/A 中位 4.264%/B 中位 −6.495%）；4 子 run 全 PARTIAL（同两 reasons）：去 `stock.roe` lift 1.214216/density A 45.07%（Δ+3.99pp）/A 中位 +8.62%、去 `stock.ocf_to_net_profit` lift 1.142536/A 中位 −0.642%、去 `stock.debt_ratio` lift 1.188660/A 中位 +1.627%、去 `stock.net_margin` lift 1.122613/A 中位 −0.092%；ocf/debt/net 与复核者独立「仅条件移除」重构精确一致；roe A 侧含 9 条 baseline-U→A；**子 run 无 counts/totals（仅 aggregate+delta，不编造）**；仅去 roe 略增、其余 lift 下降；全未解决 UNPROVABLE/无 walk-forward，不构成 alpha；旧首跑 `bt-60afa27480c360dd` 归档 `runs/pre_fix_review_fail/` | `reports/217` §9；`docs/evidence/evidence-backtest-extras-2026-12-29.json`；`runs/*.summary.json`；`review-round2.md`（cost/10y/joint/ablation PASS） |
| D-WEB | **Web 只读接入**：前端新路由 `/industry-research`（页面 `IndustryResearchPage.vue`，菜单「行业研究」）；后端 `/api/industry-research/{overview,year/{year},query,backtest-summary}`（复用 `industry_screen` 单一查询/校验/信任逻辑；`VD_INDUSTRY_HISTORY_ARTIFACT`、`VD_BACKTEST_SUMMARY_PATH` 可覆盖；artifact 缺失 503 可读提示、坏 artifact 422 不伪造；trust 5 false 原样透传）；`/backtest-summary` 读 `app/resources/backtest/results_summary.json`（schema `backtest_results_summary_v1`，缺失→available false；**2026-12-29 已创建，7 runs（primary/extended/longhold_5y/cost/10y/joint/ablation），GET 200 available=true**）；只读、无写操作。**前端用严格 lock 安装**：worktree `npm ci` 302 packages；**根仓库 `frontend/node_modules` 实际版本 ≠ lock**（vue 3.5.47 vs lock 3.5.40 等 9 项）→ 不要把它当验收依赖（曾用 root junction 出现既有 `screening-rule-editor` 失败 255/257；紧 lock 安装后 **257/257**）。build 后 tracked `app/web/static/index.html` 引用新哈希（index-CUKrUMvJ→index-Bm-_mzfT、css B_Igvc3j→C9XauxpQ、auto-progress BWFU2Txi→CXtm4YIh）；assets gitignored；build 的 `frontend/dist/index.html` 混合 CRLF→静态 index.html 归一 LF（diff 仅 3 行 6 处）。测试：后端 33 passed、lint/build 通过、前端 257 passed | `reports/217` §10；`docs/evidence/evidence-web-integration-2026-12-29.json`；`web/PROGRESS.md`；`tests/regression/test_industry_research_api.py`、`frontend/tests/component/industry-research-page.test.ts` |

## 70. 2026-12-29/30 第二轮穷尽收口与独立审计（`reports/218`）

| # | 硬约束/事实 | 依据 |
|---|---|---|
| D-SHARE-EXHAUST | **全行业真实份额在“匿名免费公开、不登录/不付费、不绕过验证码/WAF”原则下已穷尽官方 36 + 爱好者/社区/平台 51 个来源（24 条失败/受限未验证），仍 `not_covered/blocked`。** 不是只查年鉴：下载 4 组免费爱好者数据均非行业口径（`lixinhua2333` 3,311×1,057/1949–2020/年度×省份、`xinyilea` 1996–2020 省份、`nvmioi` 上市公司×月单公司、`willianoliveiragibin` 实为南非错标）；贴近需求的第三产业年鉴/工业年鉴/规上月度/行业 HHI 全付费/积分/登录回复/公众号私域且只覆盖规上工业(3/19 L1)或服务业企业法人部分年份；官方新增 2023 五经普年鉴 16 XLS 可解析、覆盖 15/19 L1 的 2023 企业法人/调查单位营收（K 部分；A/E/S 无），但仅普查年、仅企业法人、不含个体/行政事业。**不能构成 2018–2024 年度 19 L1 全行业分母；不做部分口径变体、不插值、不把规上/普查当全行业；不证明受限/私域/未索引分享不存在。** 现有 CR3/CR5/HHI 仍上市公司披露营收代理并披露非全行业 | `reports/218` §2；`docs/evidence/evidence-phase2-share-exhaustive-2026-12-29.json`；`share_official/HANDOFF.md`、`sources.json` 36、`coverage_matrix_19L1.*`、`raw/`108；`share_hunter/HANDOFF.md`、`sources.json` 51/24/4、`raw/`365（99MiB）；`review-share-exhaustive.md` PASS（must-fix 0；36/51/24、raw108+365、4 下载、2023 16 XLS 15/19 L1 合计；nits 已吸收） |
| D-OFFICIAL-V5-CAND | **官方 2024 非金融 v5 提议已补 6 行 flagged False NULL 并审为非认证候选、已 `--replace` 导入 `backtest.official_financial_candidate`。** v5 `ledger_2024_nonfin_v5_proposed.parquet` sha `30e3e56827b6662d7032b1b6c77c148fff26af5331d18d089cc3f23198bf754a`（29,994 行×61；非空 21,642/空 8,352；rmr 2,552 行/1,717 只；certified=0）；相对 v4 值 diff=6 NULL→非空、0 非空→NULL/值变；flag-only 13 + evidence-only 5（24 changed rows）；`values_above_label_layout` 7 只×6=42；全量扫 24,995 BS 行无 6 行外新增；6 行原文/2025 比较列核真（603062 short/due/lease、605058 short、603895 due、600081 due）。`review-official-v5` PASS（仅 candidate；nits 5 evidence-only、C2 002538、C3/C1/C4 未做）。导入：备份 `C:\VD-backup-accept\valuedashboard.PRE-OFFICIAL-CANDIDATE-20261229-153443.duckdb` 29.42GiB sha `b24c4ec3…`（D 余不足 29.42GiB 故用 C；D 3 备份保留）；289.2s；main 89 对象指纹 `e83b41fd…` before/after 同；official_financial 未建；in-txn/post verify PASS；verify-only 22/22；DB candidate 29,994/非空 21,642/rmr 2,552/certified 0/available_at 0；import_backtest verify PASS。**C2 原型 4,999/4,999 一致但 002538 待裁、time_verified 未签；C3 全量（4,920/79/19；4,939 行 12.27GiB；183 行/114 只修订；977/370 重述 triage；header-aware comparator）未做；C1 独立逐值（约 1,296 非空格、60–180 人时）未签；C4 不可执行/无 official 表/loader；仍不称 certified/PIT/完整** | `reports/218` §3；`docs/evidence/evidence-official-v5-candidate-2026-12-29.json`；`official-next/HANDOFF.md`、`v5_summary.json`、`v5_vs_v4_diff.json`、`values_above_scan.json`、`c2_available_at_prototype.*`、`c3_feasibility.json`、`c1_c4_feasibility.json`、`review-official-v5.md`；`official-v5-import/import-v5.json`、`verify-v5.json`、`import-backtest-verify-after-v5.json` |
| D-DELIST-2 | **退市 147 只原文核验 + allowlist 模型：160 只/304 条 no_cash，但旧结论仍 UNPROVABLE、不填末价、不改引擎/主 run。** 147/147 拿到 PDF（146 只 no_cash + 600978 `other`：部分要约 1.15 元/股×88,972,201 股=6% 总股本、预受按比例约 18.78% 推导；非全额/非结算价，移出 allowlist）；600240 拟部分要约 5% 已终止未实施→仍 no_cash 边界（敏感性 159/301）；旧 14 只 prior no_cash。167 只/317 条=no_cash 160/304（B301/A3）+swap 1/1（000780）+cash 5/8+other 1/4（600978）+unknown 0/title-only 0；页数修正 428/39/153（旧记 575/53/194 为 off-by-one，摘录页不变）；2016/2018 非退市 55 条/48 只（2016 27=partial20+unresolved7；2018 28=partial18+price_tail10；45 entries/47 事件出现/41 唯一）公告 41/41 + 10/10 price-tail 证据补齐，**resolved=0**、旧 run 仍 UNPROVABLE。allowlist 模型（MODELLED、非 settled/不写 DB/不填 TerminalInfo）：M1 主 160/304 末价 B unprov **133**（30/26/30/32/15；1.3471/1.0820/1.0985/1.0168/0.4842%；A2、AB135）；M2 offer 假定 5 条→**128**（28/25/29/31/15；1.2573/1.0404/1.0619/0.9851/0.4842%）；M3 剔 600240→**136**（31/27/31/32/15；1.3920/1.1236/1.1351/1.0168/0.4842%）；2016–2019/2016–2018 仍>1%；`no_walk_forward_split` 永久 PARTIAL。blanket 反例 000780 +206.72%/601028 +94.74%/600213 −10.42%/600705 −1.40%；`review-delist-phase2` PASS、`review-delist-allowlist` PASS（2 nit） | `reports/218` §4；`docs/evidence/evidence-phase2-delist-2026-12-29.json`；`delist-verify/HANDOFF.md`、`classification_phase2.*`、`nondelist_phase2.*`、`allowlist_optin_model.*`、`ALLOWLIST_OPTIN_MODEL.md`；reviews |
| D-WEB-DB | **Web 行业研究只读源：`VD_INDUSTRY_RESEARCH_SOURCE=auto|db|artifact`；DB 优先、缺失回退、坏内容 422（auto 不静默回退）、db-only 缺 503；短 read_only 连接/仅 SELECT/无缓存/无写；DB-only 从 `backtest.industry_panel_history` 3,325 行重建 artifact 过同一 validate/_dispatch_query；展示字段缺省 omitted_fields；匹配 artifact sha 才补展示、不匹配不复用；manifest 缺 key/value、坏 year_meta 键、坏 provenance→422，ImportError→503。** 测试 57 passed（33 artifact+24 DB），ruff/RG；真实正式库只读前后 size/mtime 不变、无 WAL；E2E 临时 8907 DB-only（artifact 缺失、只挂 router+SPA，未启 create_app/未碰8765、已关闭）：Playwright 54/54、6 API 200、0 pageerror、8 截图、真实年份/指标/Top5/过滤/局限/摘要交互；`review-web-db-phase2` 首轮 FAIL M1（坏 manifest/year_meta）→修后 PASS。未跑完整 create_app E2E、DB-only 展示字段缺省需 importer v2、页面不显示 data_source（已披露） | `reports/218` §5；`docs/evidence/evidence-phase2-web-db-2026-12-29.json`；`web-next/HANDOFF.md`、`e2e/playwright_report.json`、reviews；代码/tests |
| D-BT-10Y-EARLY | **新增 10 年持有早期 4 cohort（2013–2016，回顾性探索），旧单 cohort 2016 定义未改。** 新定义 `..._longhold_10y_early_cohorts.json`：rule/eligible/thresholds/execution(gross 无成本)/benchmark 与旧 10y 逐键同；price window 2012-01-01..2030-10-09；旧 hash `5d5d4fbe…` 不变；正确口径 5,481 codes run `bt-300b266d78f18b83`（24,414,306 B；sha `293a3c1f…c50f`；snapshot `1ea29c09…`；result `300b266d…7142e`）**PARTIAL**；A399/B8083/U117/E1912；四窗全 PARTIAL；2016 与旧 10y 逐 code 0 差异（交叉核对非独立；两 run securities 均 5,481）；A 密度/中位胜 4/4；2015 A 绝对中位 −7.17%（仍>B −25.93%，不可写 A 输 B），B 10.08%/140 退市全未结；2016 B 8.31%/173 仅 8 settled；2013 A77.54/B72.99、2014 A39.83/B20.89；4 窗重叠非 iid；**2013–2016 早于冻结规则选定日 2021-12-31 → 回顾性 in-sample、非 OOS/非 alpha**；无成本；2017–2020 10y exit 2027–2030 不可得；诊断首跑（未传 codes，6,289 证券、U210、st/suspend_unavailable）保留不作结论；2014 2/2015 4 条 exit_date=None；`review-10y-early` PASS（must-fix 0） | `reports/218` §6；`docs/evidence/evidence-phase2-10y-early-2026-12-29.json`；`bt10y-early/HANDOFF.md`、`runs/early_10y.*`、`review-10y-early.md` |
| D-BT-JOINT-2 | **联合筛选不调阈值、不重跑；旧八窗 A=0 负结果维持。** 任何来源可辩护 ROIC≥0.08/0.10/0.15 × VOL≤0.15 各年交集空；2018–2024 行业 ROIC5 最大 0.0753<0.15、≥0.15 通过 0；VOL5≤0.15 仅 J 等；2016/17 ROIC5 100% 不可评且 VOL 通过 0；弱负相关 −0.23（run 70 对/artifact 88 对）；根因阈值/量级/19 粗 L1/早期数据缺口，不是“概念互斥”；旧“四维”实为 4 个 5y 近似（缺 CR/HHI/CapEx/OCF/估值/长期收益；VOL 用 5y std；leader0.66 非1.0；FCF 单年非 5y 累计）。formation 后移不保证 A>0（2018 target2017 仍 1/18 可评；≥2019 可评但旧阈值仍 A=0）；早期债务 main.balance_sheet 有年值但无 available_at/版本，不能补成 PIT。**不调阈值、不重跑；source-aligned v2/早期债务 derived 另立项未做** | `reports/218` §7；`.planning/2026-12-29-phase2/joint-next/PLAN.md` + probes；旧 `reports/217` §9、`evidence-backtest-extras` |
| D-OFFICIAL-HISTORY-2 | **FY2015–FY2023 9/9 年已流式抽成 candidate（作者侧自动校验；非认证/未入 DB；C1/C2/C3/C4 未做）。** 2026-12-30 00:45 finalize；reports 33,093/抽成 32,851/失败 242(0.73%)；账本 198,558 行；非空 117,621/空 80,937；fill 59.24%；下载 131.512GiB；实际墙钟~2h35min（6 lane×5 workers；lane wall 和 4.88h）；D 最低 9.143GiB；peak work 92MB/RSS 335MB；无 429/555。2020 分母 3,841（002042 staging 仅更新公告、无有效原报标题→no_valid_title 缺 1，不编数）；2022 all_ok=false 仅 301359 capex null-claim（rmr=true）；2023/2021/2017 fix 合并（000938/600500/605090/605123；300357/600320；300585）；失败 bs+cf 132/bs-capex 56/cf-only 30/无文本 19/bs-no-value 5；rmr 26,047 行/15,547 只 47% 未审；非空仅作者侧自动一致、非语义正确；跨年可比 105,763→等 102,267/差 3,496(3.3%)/>5% 1,935/×1000或1e6 缩放 25/单位假设 109 行；早期 fork 年份（2018/2022 较早 fork；2015/2016/2019/2020 缺 BS 调整表补丁）残余风险；建议最新 fork 抽样/重跑 ~84GiB；数字仅 candidate、不得称正确/认证。 | `reports/218` §9；`official-history/PILOT_REPORT.md`、`full_history_summary.json`、`HANDOFF.md`、`runs/full20*/summary.json`；`docs/evidence/evidence-official-history-2015-2023-2026-12-29.json` |
| D-AUDIT-2 | **首轮 auditor PASS + MF1/MF2 已修；final audit 第二轮实质 PASS、must-fix 4 项（历史 HANDOFF 状态/份额措辞/份额缺独立 review/收尾文档）已处理。** MF1：22 修正非空保留 flags/rmr 无 quarantine；173 NULL 带 quarantine/values-above/split flag+rmr；190 quarantine 全 NULL；195 rmr true/unflagged 0；已知错型扫描限定。MF2：`reports/216` status superseded + superseded-by 217；STATUS 216 行逐字归档 `reports/219`（historical）；217 §13 改 214 仍 approved、216 superseded；STATUS 无 216 引用；RG1–10 pass。final audit 独立核 v5/DB/备份/退市/Web/10y/拆分计数/MF1-MF2；份额措辞加范围；补 share review；历史按完成时真实状态写；收尾文档/提交需完成。`FINAL_AUDIT.md` 第二轮已完成实质 PASS；must-fix 4 已处理（MF1 历史 HANDOFF 改 IN_PROGRESS→COMPLETED 9/9+证据；MF2 份额措辞限定；MF3 review-share PASS；MF4 收尾文档/提交/推送）；Addendum 对历史 9/9/证据核验（见 `FINAL_AUDIT.md` Addendum）。 | `.planning/2026-12-29-phase2/AUDIT.md`、`FINAL_AUDIT.md`、`AUDIT_facts.json`、`FINAL_AUDIT_facts.json`；`reports/218` §8；`reports/217`、`reports/216`、`reports/219`；`docs/STATUS` |
| D-RESOURCE-2 | **磁盘/备份：** 正式库 `data/valuedashboard.duckdb` 29.42GiB；D 保留 PRE-BACKTEST 28.79GiB、PRE-INDUSTRY-PANEL 29.42、PRE-OFFICIAL-CANDIDATE-20261229-081015 29.42（不得删）；C 新增 v5 备份 `C:\VD-backup-accept\valuedashboard.PRE-OFFICIAL-CANDIDATE-20261229-153443.duckdb` 29.42GiB sha `b24c4ec3…`；C 余量约 74.8GiB、D 余量约 12.8GiB（历史流式+bt10y 期间曾 9.3GiB，bt10y 临时文件后恢复）；写库前备份 29.42GiB 在 D 不够时显式 `--backup-dir C:\VD-backup-accept`，C 备份与 D 三份均保留；历史流式用 low temp、D floor 4GiB；不得关闭/删除备份 | 本会话记录；`official-v5-import/import-v5.json`；C/D drive checks；`docs/reports/218` §10 |
| D-DOCS-2 | **文档状态：** `reports/217` approved（第一轮，含 MF1 修正）；`reports/216` superseded（正文不改，仅 front-matter）；`reports/219_STATUS_HISTORY_ARCHIVE_2026-12-29_216.md` historical；`reports/218` approved（第二轮，本轮扩展，不 supersede 217）；STATUS 加第二轮行；README 加第二轮块；KB §70 + 旧行补第二轮注；`reports/214` 仍 approved；RG pass | 本报告/STATUS/KB/README；`scripts/check_rework_guards.py`；`reports/217` §13 |
