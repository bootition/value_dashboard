---
title: 文档地图（Documentation Map）
status: approved
category: decisions
created: 2026-07-31
last-reviewed: 2027-01-02
---

# 文档地图（Documentation Map）

本目录按 **docs-as-code 规范**（Diátaxis 四象限 + ADR + ISO/IEC 26511 生命周期）组织。
**阅读顺序以 `AGENTS.md` §1 为准：`reference/CODE_MAP.md` → `STATUS.md` → 本文件 → `runbooks/ops-knowledge-base.md`（按需 grep）。** 历史文档一律不构成当前结论。

## 目录结构

| 路径 | 类型 | 内容 | 是否当前有效 |
|---|---|---|---|
| `STATUS.md` | 状态 | **当前状态唯一权威**（Verdict、剩余缺口、进行中工作） | ✅ 是 |
| `decisions/` | 决策 | PRD、技术约束、规划类（长期有效的合同与决策） | 01 当前；02–04 historical |
| `reports/` | 报告 | 审计/验收/审查等事件型快照 | 当前结论以 `STATUS.md` 所列报告为准；其余仅为发现/修复事实 |
| `runbooks/` | 手册 | 运维/证据保全操作手册 | ✅ 是（首次使用指南 + O2 运维四册） |
| `contracts/` | 合同 | 正式签署的设计合同 | ✅ 是 |
| `skills/` | 技能 | 可加载的操作流程：`composite-indicator`（指标口径）、`hard-facts-registry`（硬数字发布）、`multi-agent-safe-session`（多会话与租约） | 按需加载；开工隔离、改指标/写数字前使用对应入口 |
| `reference/` | 索引 | 代码地图（`CODE_MAP.md`：想改 X 就读 Y）、认知成本基线 JSON | ✅ 是；删除只看 CODE_MAP §9 与 AGENTS 保留清单，`reports/136` 仅历史追溯 |
| `evidence/` | 证据 | 机器生成的证据 JSON（evidence-*.json、evidence-s0/s1 事故证据） | 证据，非结论 |
| `archive/` | 归档 | 已废弃/完成的研究快照、执行计划（含 superpowers/） | ❌ 否（只读） |

## 文档生命周期（Lifecycle）

```
draft → approved → superseded → archived
```

| 状态 | 含义 | AI/读者处理方式 |
|---|---|---|
| `approved` | 当前有效结论 | 可作建议依据 |
| `superseded` | 已被更新文档取代（见 front-matter `superseded-by`） | 仅作追溯证据，**不得**作为当前结论 |
| `historical` | 已完成使命的历史决策（不再演进） | 同上 |
| `archived` | 已归档 | 不读（除非追溯历史） |

每个文档头部 YAML front-matter 示例：

```yaml
---
title: 数据重建最终报告
status: superseded        # approved | superseded | historical | archived
category: reports         # decisions | reports | runbooks | contracts | archive
created: 2026-07-31       # 可选
last-reviewed: 2026-07-31 # 必填：最后核验日期
supersedes: ...           # 可选：取代了谁
superseded-by: ...        # 可选：被谁取代（相对 docs/ 的路径）
---
```

## 当前有效的文档（Current Truth）

> **防漂移约定（2026-09-01）**：本文件不再逐条复制报告清单。报告级 Current Truth 的唯一入口是 `STATUS.md` 的「当前有效文档（Current Truth）」表；任何报告能否作为当前结论，以其 front-matter `status: approved` 且登记于该表为准。`superseded` 文档禁止作为当前结论引用。

| 类别 | 当前入口 |
|---|---|
| 状态唯一权威 | `STATUS.md` — Verdict / 剩余缺口 / 进行中工作 / 当前有效文档表 |
| 产品需求 | `decisions/01_PRODUCT_REQUIREMENTS_V1.md`（活文档） |
| 技术约束（历史选型） | `decisions/02_TECH_CONSTRAINTS.md`（historical，仅追溯；当前需求以 `decisions/01` 与 CODE_MAP 为准） |
| 报告（事件型） | `reports/` — 事件证据，不自动等于当前结论；当前交接见 `reports/227_PROJECT_MINIMAL_SCOPE_AND_CLEANUP_2027-01-02.md`（项目自身最小化清理，2027-01-02）；前一轮交接 `reports/226_ORIGINAL_THREE_QUESTIONS_REVIEW_2027-01-01.md`、修复状态 `reports/225_P0_CLOSURE_MINIMAL_BACKUP_AND_DISK_GATE_2027-01-01.md`、更早审计 `reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md` 仍有效；新增前手工核对可见分支的报告号，合入前重编号、跨分支同号时引用写全文件名 |
| 运行手册 | `runbooks/` — user-first-use、ops-backup-restore、ops-auto-update-retry、ops-data-rebuild、ops-build-release-s1、ops-duckdb-rebuild、ops-knowledge-base（`s0-evidence-preservation` 已 `historical`，仅作 07-22 事故证据口径留档） |
| 合同 | `contracts/path-isolation-contract.md` |

> **报告编号不是锁。** 2026-12-31 实测两分支都取了 221；`session_preflight` 的报告号检查（随后已回退）未能阻止，反而形成 RG6 之外的第二个解析实现。新增仍需人工核对，合入由 `.githooks/pre-merge-commit` + RG6 拦，后取号者改名；跨分支同号时引用写全文件名。

## 新文档流程（Checklist）

1. 判断类型：**AI 行为规则 → 仓库根 `AGENTS.md`（唯一，禁止在 docs/ 下新建规则/教训文档）**；合同/PRD → `decisions/`；事件报告 → `reports/`；操作手册 → `runbooks/`；可复用流程 → `skills/`；证据 → `evidence/`；其余 → 会话产物放 `.planning/`
2. 加 front-matter（status/category/last-reviewed，必要时 supersedes/superseded-by）
3. 若产生或取代结论 → 更新 `STATUS.md`
4. 若旧文档被取代 → 改其 `status: superseded` + `superseded-by`（永不删除）

## 编号对照（迁移说明）

2026-07-31 之前的历史文档原位于 `docs/` 根目录，编号 01–29：
01–04 → `decisions/`；05–29 → `reports/`；`evidence-*.json`、`evidence-s0/`、`evidence-s1/` → `evidence/`；`superpowers/` → `archive/superpowers/`。历史文档内部对旧路径的引用（如 `docs/11_RED_TEAM_AUDIT_V2.md`）为历史记录，未逐一改写，按 `docs/` 下新位置解释即可。
