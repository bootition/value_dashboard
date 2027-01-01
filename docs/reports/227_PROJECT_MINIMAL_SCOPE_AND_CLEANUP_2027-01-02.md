---
title: 项目自身最小化清理与保留边界（2027-01-02）
status: approved
category: reports
created: 2027-01-02
last-reviewed: 2027-01-02
related: reports/225_P0_CLOSURE_MINIMAL_BACKUP_AND_DISK_GATE_2027-01-01.md, reports/226_ORIGINAL_THREE_QUESTIONS_REVIEW_2027-01-01.md, reports/126_CODE_LEVEL_FIXES_2026-11-16.md, reports/120_DATA_ASSET_FIX_IMPLEMENTATION_2026-11-14.md
---

# 项目自身最小化清理与保留边界（2027-01-02）

> 用户复核上一轮“只删四份全库副本”后指出：最小方案应当是让**项目自身**保持最小，
> 只保留必要备份与必要数据，不能放任项目产物持续膨胀。本轮只盘点、清理 value-dashboard
> 项目自身的 C/D 占用；Steam、个人资料、非项目软件一律没有纳入清理，也没有被删除。

## 0. 一页结论

1. **清理前项目归属约 116.6 GiB**（同一口径不含 TEMP 约 116.1 GiB）：主工作树 75.03、D 盘冷库三根 8.50、C 盘唯一全库备份
   29.42、`C:\VD-c3-scratch` 3.16、项目式 TEMP 约 0.52。主树中最大项为正式数据
   `data/` 30.14、`.agents` 34.71、`额外资料` 5.35、主 `.planning` 3.51。
2. **本轮清理分两类**：① 按“已合入、可再生”判断，移除 8 个已经合入当前分支的旧 worktree
   （Git 分支全保留；D 实测 +1.43 GiB）并清 9 个旧 temp 根（<0.01 GiB）；② 经用户明确批准，
   删除旧交付数据包 `2026.09`（1.485 GiB）与未合并 `us-market-validation` 本地工作数据
   （11.086 GiB；分支代码与报告保留）。本轮动作对 D 的实测贡献 **14.031 GiB**
   （1.436+12.595）；从清理开始到结束 D 净增 8.792 GiB，差额 5.239 是等待裁决期间其他活动消耗。
3. **保留的才是必要部分**：C 盘唯一备份约 29.42 GiB；冷库 8.50 GiB（含
   `vd-cold-archive-raw-staging` 的 274,249 条**唯一**原始响应）；正式库与运行快照
   30.14 GiB；`额外资料` 5.35 GiB 是 CSMAR 导入/重建的源数据；活跃的 audit-backtest
   数据审计 `.planning` 19.76 GiB 与 C3 文本缓存 3.16 GiB 按用户裁定保留；最新数据包
   `2026.11` 及其 manifest 保留（资产健康规则读取）；当前维护回滚备份保留。
4. **清理后**：D 盘空闲 99.253 GiB（已用 553.617/652.870），C 盘空闲 92.857 GiB
   （已用 206.191/299.049）；主树物理约 61.086 GiB；项目归属约 102.2 GiB
   （不含仍未归类的项目式 TEMP 约 0.51 GiB）。D 盘的大头仍是 Steam/个人资料等非项目，
   本轮不碰，因此这不是“把 D 盘清空”。
5. **边界与未做**：没有新增规则编号/门禁，没有写正式库、跑全量 S1、启 Web 或恢复演练；
   audit-backtest 内约 7.84 GiB 的无直接引用旧 staging 候选未清（需该分支 owner/逐路径确认）；
   未确认所有通用 TEMP；主工作树已有的 `app/web/static/index.html` 改动并非本轮产生，未触碰。

## 1. 清理前盘点（2027-01-01 22:45–22:52，只读）

- 范围/口径：主工作树是 `D:\Mr.Q\掌控经济\value-dashboard`，当前工作目录是它的 linked
  worktree；两者分开测量。盘点时共有 **13 个 linked worktree**。
- junction 口径：部分 worktree 的 `.venv`/`frontend/node_modules` 只是指向主树的 Junction，
  直接累计会重复显示为可释放空间；本轮只把**真实独立文件**计入可清范围。
- 独立只读盘点记录（本机）：`.planning/2027-01-01-project-minimal/project-cleanup-scout.md`；
  worktree 盘点数据同目录 `project-fs-current.json`。主树当时有三处 junction 目标被重复计入，
  核对后采用 scout/物理口径：`.agents` 34.711、`data` 30.137、`额外资料` 5.352、
  `.planning` 3.513、`.venv` 0.696、`frontend` 0.390。

| 项目归属 | 清理前 GiB | 说明/依据 |
|---|---:|---|
| 主工作树（全部顶层仓库资产） | 75.03 | 数据 30.137、`.agents` 34.711、`额外资料` 5.352、`.planning` 3.513、`.venv` 0.696、`frontend` 0.390 等 |
| D 冷库三根 | 8.502 | `vd-cold-archive` 5.065 + `…-20261115-r17` 0.402 + `…-raw-staging` 3.035 |
| C 唯一全库备份 | 29.423 | `C:\VD-backup-accept\valuedashboard.PRE-OFFICIAL-CERTIFIED-20261231-063702.duckdb`，31,592,820,736 B |
| C3 文本缓存 | 3.162 | `C:\VD-c3-scratch\txt`，4,996 个 txt；pdf 目录为空 |
| 项目式 TEMP | 约 0.524 | 独立盘点员按项目风格匹配 249 项（其中较早约 0.507）；本轮只清工具确认安全的所有者根 |

**必须保留（本轮前已核验、清理后仍在）**

- `data/valuedashboard.duckdb` 约 29.42 GiB、`data/screening_snapshot.duckdb` 约 0.45 GiB
  及 SQLite 运行状态/小备份：运行必需。
- C 盘全库备份：按 2027-01-01 最小备份裁定只留此一份；本轮未新增、未删除。
- 冷库三根：`D:\vd-cold-archive`（partitioned raw/source audit）、r17（17 张静态表的
  `read_parquet` 目标）、raw-staging。**raw-staging 不是重复垃圾**：只读实测其 4 文件
  共 274,249 行/哈希，与正式分区 33 个 part 的 164,651 行/哈希**完全不重叠**；
  `reports/126` 明确记录它们是在清理 17.18 GB staging 表前导出的唯一原始响应，
  删了会永久丢失；必须保留。
- `额外资料` 5.352 GiB：gitignored 的 CSMAR C17 商业源数据；10+ `scripts/import_csmar*.py`、
  `app/core/industry_history.py:107`、适配器与测试支撑直接引用，不是旧导出。
- `C:\VD-c3-scratch\txt` 3.162 GiB：audit-backtest 当前报告 220 与
  `evidence-phase3-history` / KB / official-c3 脚本引用的 C3 文本缓存；PDF 已删，
  这些 txt 是后续 C3/C4 复核所需的本地文本来源，按用户裁定保留。
- 活跃 `audit-backtest-data-readiness` 的 `.planning` 19.764 GiB：分支 2026-12-31 仍在提交
  （a2fd6c3），报告 220/223 直接引用其中 phase2/official-history/full-completion 数据；
  按用户裁定不停止工作、不删证据。
- 最新数据包 `vd-datapackage-2026.11-20261115`（约 1.303 GiB，含 manifest）与两个
  maintenance 回滚备份：`app/core/quality/asset_health.py::_latest_package_manifest`
  需要最新 manifest；维护回滚/既有报告引用（r206/p06）保留。
- 主树 `.venv` 0.696、`frontend` 源码+真实 node_modules 0.390：运行/测试所需；共享
  junction 目标保持完整（清理后核对 `.venv` 仍有 16,634 个文件）。

## 2. 用户裁定与执行

用户 2027-01-02 明确选择：**旧交付包与 us-market 本地工作数据“两项都清理”；
audit-backtest 与 C3 审计数据“保留”。**

| 已清理对象 | GiB | 文件数 | 动作与影响 |
|---|---:|---:|---|
| 8 个已合入当前分支的旧 worktree | 1.38（其中真实 venv 1.239） | — | `git worktree remove --force`；对应 8 个 Git 分支全部保留；先解开指向主树的 `.venv`/`node_modules` junction，主 `.venv` 与 node_modules 目标完好在位 |
| `.planning/vd-datapackage-2026.09-20260920` | 1.485 | 35 | 用户确认删除；1,595,017,866 B；**不可再生**的历史交付快照，删后无法还原 2026-09 发布内容；最新 2026.11 包保留 |
| us-market `.planning/2026-12-17-global-market` | 11.086 | 11,132 | 用户确认删除；11,903,135,493 B；仅删除本地工作数据，us-market worktree（整体约 0.25 GiB，其中 venv 约 0.23 GiB）、分支代码、报告保留；该分支 5 条以 `pytestmark_staging` 标记的数据契约测试会 skip（另有 1 条条件 skip），以后需重建 staging |
| `temp_hygiene` 旧所有者临时根 | <0.01 | 9 个根 | `--older-than-minutes 60 --include-legacy --execute`；未使用更宽的 `--include-tmp` 以及其他应用临时目录 |

八个被移除工作区是：audit-rework-onboarding-architecture（c3686b0）、finish-refactor-backlog
（165f985，detached）、fix-data-defects-ebitda、fix-dsl-unit-dimension、fix-log-fd-throughput-ui、
fix-quarterly-coverage-fallback、fix-update-speed-abcd、midea-round2-duanyongping；均已是
当前分支 HEAD（e595bdc）的祖先。清理后 worktree 列表剩主树 + 5 个 linked（当前、audit-backtest、
fix-first、global-markets、us-market）；audit-backtest/fix-first/global-markets/us-market 四分支仍在。

## 3. 清理后的状态与控制度量

- 2027-01-01 22:54 清理前驱动读数：D free 90.461 GiB、C free 92.864。移除 8 个旧 worktree 后
  D free 91.897（+1.436）；清旧 temp 后 C free 92.867（+0.003）。
- 等待用户裁定的约 1h39 期间，删除前实测 D free 降到 **86.658**：相对 91.897 另有
  **5.239 GiB**被环境里的其他活动消耗，非本轮动作；未追查其来源。删除两项大件后
  D free 99.253（+12.595）；C 不变。
- 本轮动作的实测释放合计：D 1.436 + 12.595 = **14.031 GiB**（不含不足 0.01 GiB 的旧 temp）。
- 清理后主树物理顶层：data 30.14、`.agents` 22.25、`额外资料` 5.35、`.planning` 2.03、
  `.venv` 0.70、frontend 0.39、`.git` 0.08 等，合计 **61.086 GiB**；D 冷库 8.502 GiB，
  C 备份 29.423 GiB，C3 缓存 3.162 GiB。按主树+冷库+C备份+C3 缓存计，项目归属约
  **102.2 GiB**（不含未归类的项目式 TEMP 约 0.51 GiB）。
- D 盘当前水平：**free 99.253 GiB / used 553.617 GiB / total 652.870**（空闲约 15.2%）；
  C 盘 **free 92.857 / used 206.191 / total 299.049**（空闲约 31.1%）。D 盘已用的大头仍是非项目
  （此前审计 Steam 约 185 GiB、`D:\Mr.Q` 内个人资料约 181 GiB 等）；本轮按用户要求只清项目，
  不把个人的存在算作项目膨胀。

**验证（清理后、文档写入前）**

- `session_preflight.py --json`：**PASS，8 项全 PASS**（工作区/worktree/钩子/pytest/端口/写租约/
  磁盘/临时目录），退出码 0；运行根已清除。
- `scripts/scoped_pytest.py tests/regression/test_asset_health.py -q`：**57 passed in 45.72s**，
  退出码 0（最新 2026.11 manifest 仍在，PACKAGE_STALE 规则未被删除旧包破坏）。
- 目标路径消失检查、保留路径存在检查全部通过（`retention-check.json`）；对 us-market 分支
  worktree 执行 `git status` 仍干净，Git 分支列表保留 8 个被移除工作区对应分支；
  主 `.venv` 仍 16,634 个文件、主 node_modules 路径存在。
- 本轮未对正式 DB 或 C 备份做内容读取/写入；未跑全量 S1、Web、恢复演练；所以不对它们的
  数据正确性/可恢复性重新背书；冷库只读 parquet 校验见
  `.planning/2027-01-01-project-minimal/raw-staging-inspection.log`。

## 4. 未做、风险与后续

- **活跃审计旧 staging 候选未清**：独立盘点发现 audit-backtest `.planning` 中约最多
  7.84 GiB 的无直接文档引用旧 staging（含 `official-fin/txt_2024` 等），但该分支仍在
  C3/C4 工作中，本轮**未按零引用擅自删除**；后续需由该分支 owner 逐路径确认可退役后，
  再走本报告的保留边界。
- 未合入的 `fix-first-principles-remediation`（`.planning` 0.467 GiB）与
  `global-markets-expansion`（0.330 GiB）本地证据保留；本轮用户只批准清 us-market 工作数据。
- `us-market` 的本地数据已清，但其分支默认输入、5 条以 `pytestmark_staging` 标记的数据契约测试会跳过（另有 1 条条件 skip）/需重跑重建；
  分支代码、报告和 Git 历史保留；不要把它误说成“分支已完成”或“证据仍可直接复跑”。
- 本轮没有新增门禁/规则，也没有删除任何非项目数据；旧的通用 TEMP（非所有者根）没有
  因为“看起来像我们的”而批量清。主工作树 `app/web/static/index.html` 在盘点前已有未提交
  修改（`git -C <主树> status` 可见），不是本轮清理造成的，未触碰。
- 下一步最小化边界可复用的判据：**凭 reports/126 等证据属于唯一数据、正式库/冷库/备份/
  外部输入、仍在工作的分支直接引用的证据，不能按“占空间”删；可再生 env/已合并 worktree/
  用户明确放弃的本地工作数据才是可清对象。** 历史报告正文不改；本清理事实与当前占用
  以本报告及 `docs/evidence/evidence-project-minimal-cleanup-2027-01-02.json` 为准。
  触发节点：audit-backtest 收口/合入时立即复审其 planning 与约 7.84 GiB 候选；worktree
  合入/放弃时立即移除；全库备份只留 1 套；临时物只走 `temp_hygiene.py`。

## 5. 来源

- 报告：`reports/225`（最小备份/磁盘门禁）、`reports/226`（最近复核与 Git 事实）、
  `reports/126`（4 张 raw_response staging 导出后保留的唯一数据）、`reports/120`/`139`
  （数据包/维护备份上下文）。
- 本机记录：`.planning/2027-01-01-project-minimal/project-cleanup-scout.md`（独立只读盘点）、
  `project-fs-current.json`、`worktree-cleanup-pre.json`、`approved-big-cleanup.json`、
  `retention-check.json`、`asset-health-test.log`、`preflight-post.json`、
  `raw-staging-inspection.log`；独立复核记录 `independent-review.md`（本机）。
- 机器证据：`docs/evidence/evidence-project-minimal-cleanup-2027-01-02.json`。
