<script setup lang="ts">
/**
 * 行业研究页（2026-12-29 Web 接入）
 *
 * 只读：`/api/industry-research/overview`、`/query`、`/backtest-summary`。
 * 信任边界（研究用近似 / 非官方认证 PIT / 不可回测 / 非 alpha / 非投资建议）只从
 * API 的 `trust_banner`、`trust` 与 `scope` 读取并原样展示，前端不另写一套信任判定；
 * 数值排序/筛选语义由后端复用 CLI 查询实现，前端只负责展示与「按行业名称/代码」做
 * 当前表格的显示过滤。null 一律显示「—」+ 原因列，不填 0。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
  NEmpty,
  NInput,
  NSelect,
  NSkeleton,
  NSpin,
  NTag,
} from 'naive-ui'
import axios from 'axios'
import { friendlyErrorMessage } from '../helpers/api-error.ts'
import { fmtFixed, fmtPct } from '../utils/formatters.ts'
import type { DataTableColumns } from 'naive-ui'

// ─── API 响应类型 ────────────────────────────────────────────────────────

interface TrustFlags {
  level?: string
  banner?: string
  official_certified?: boolean
  pit_claimed?: boolean
  backtest_eligible?: boolean
  alpha_claimed?: boolean
  investment_advice?: boolean
}

interface MetricMeta {
  label?: string
  short?: string
  unit?: string
  dimension?: string
  direction?: string
  formula?: string
}

interface YearRow {
  target_year: number
  as_of?: string
  taxonomy?: string
  mode?: string
  verdict?: string
  reason_codes?: string[]
  n_industries?: number
  ok_rate?: number | null
}

interface NotCoveredItem {
  metric?: string
  label?: string
  reason?: string
}

interface OverviewResponse {
  schema_version?: string
  mode?: string
  panel_mode?: string
  trust_banner?: string
  trust?: TrustFlags
  artifact?: { artifact_id?: string; generated_at?: string; schema_version?: string }
  scope?: { mode?: string; membership?: string; metric_count?: number } | null
  years?: YearRow[]
  metrics_catalog?: Record<string, MetricMeta>
  not_covered?: NotCoveredItem[]
  limitations?: string[]
}

interface QueryRow {
  rank?: number
  year: number
  as_of?: string
  industry_code: string
  industry_name: string
  value: number | null
  unit?: string
  n_effective?: number
  n_total?: number
  null_reason?: string | null
  status?: string | null
}

interface QueryResponse {
  mode: string
  metric?: string
  metric_meta?: MetricMeta
  year?: number | null
  unit?: string
  direction?: string
  order?: string
  threshold_applied?: boolean
  n_considered?: number
  n_with_value?: number
  n_null?: number
  n_matched?: number
  n_returned?: number
  requested_top?: number
  rows?: QueryRow[]
}

interface SummaryHighlight {
  label?: string
  value?: string
}

interface SummaryRun {
  key?: string
  label?: string
  verdict?: string
  reason_codes?: string[]
  counts?: Record<string, number>
  highlights?: SummaryHighlight[]
  note?: string
}

interface SummaryTrust {
  level?: string
  banner?: string
  official_certified?: boolean
  pit_claimed?: boolean
  alpha_claimed?: boolean
  investment_advice?: boolean
}

interface BacktestSummaryResponse {
  available?: boolean
  message?: string
  schema?: string
  updated_at?: string
  notes?: string
  runs?: SummaryRun[]
  trust?: SummaryTrust
}

type TopSelection = 'all' | '5' | '10'
type VerdictTagType = 'default' | 'success' | 'warning' | 'error' | 'info'

// ─── 常量与展示辅助 ──────────────────────────────────────────────────────

const TRUST_KEYS = [
  'official_certified',
  'pit_claimed',
  'backtest_eligible',
  'alpha_claimed',
  'investment_advice',
] as const

const TOP_OPTIONS: { label: string; value: TopSelection }[] = [
  { label: '全部（按指标方向排序）', value: 'all' },
  { label: 'Top 5', value: '5' },
  { label: 'Top 10', value: '10' },
]

const COUNT_ORDER = ['A', 'B', 'U', 'E'] as const

function formatMetricValue(value: number | null | undefined, unit: string | undefined): string {
  if (value == null) return '—'
  switch (unit) {
    case 'ratio':
      return fmtPct(value)
    case 'x':
      return fmtFixed(value, 2, 'x')
    case 'percentile_0_100':
      return fmtFixed(value, 1)
    case 'count':
      return Number.isInteger(value) ? fmtFixed(value, 0) : fmtFixed(value, 2)
    case 'index_points_0_10000':
      return fmtFixed(value, 0)
    default:
      return fmtFixed(value, 4)
  }
}

function verdictType(verdict: string | undefined): VerdictTagType {
  const text = (verdict ?? '').trim().toUpperCase()
  if (['PASS', 'OK', 'CERTIFIED', 'SUCCESS'].includes(text)) return 'success'
  if (text === 'PARTIAL') return 'warning'
  if (['FAIL', 'FAILED', 'ERROR', 'REJECT'].includes(text)) return 'error'
  return 'default'
}

function countItems(run: SummaryRun): { key: string; value: number }[] {
  const counts = run.counts ?? {}
  const extraKeys = Object.keys(counts).filter(
    (key) => !(COUNT_ORDER as readonly string[]).includes(key),
  )
  return [...COUNT_ORDER.filter((key) => key in counts), ...extraKeys].map((key) => ({
    key,
    value: counts[key] ?? 0,
  }))
}

function highlightsOf(run: SummaryRun): SummaryHighlight[] {
  return Array.isArray(run.highlights) ? run.highlights : []
}

function reasonsOf(run: SummaryRun): string[] {
  return Array.isArray(run.reason_codes) ? run.reason_codes : []
}

// ─── 状态 ────────────────────────────────────────────────────────────────

const overview = ref<OverviewResponse | null>(null)
const overviewLoading = ref(false)
const overviewError = ref('')

const selectedYear = ref<number | null>(null)
const selectedMetric = ref<string | null>(null)
const topN = ref<TopSelection>('all')
const industryFilter = ref('')

const table = ref<QueryResponse | null>(null)
const tableLoading = ref(false)
const tableError = ref('')

const summary = ref<BacktestSummaryResponse | null>(null)
const summaryLoading = ref(false)
const summaryError = ref('')

let overviewGeneration = 0
let tableGeneration = 0
let summaryGeneration = 0
let tableController: AbortController | null = null

// ─── 计算属性 ────────────────────────────────────────────────────────────

const trustFlagsText = computed(() =>
  TRUST_KEYS.map((key) => `${key}=${String(overview.value?.trust?.[key] ?? '—')}`).join(' · '),
)

const modeNote = computed(() => {
  const mode = overview.value?.scope?.mode ?? overview.value?.panel_mode ?? overview.value?.mode
  if (mode === 'A') {
    return 'mode A · 逐期 as-of 动态行业成员（未认证近似）：按 as-of 当日 15:00 前已公开的行业标签选成员；未做官方 PIT 认证，不可回测。'
  }
  if (mode === 'L') {
    return 'mode L · latest-restated（最新标签回填历史；非 PIT、不可回测）。'
  }
  return mode ? `模式 ${mode}：非 PIT、不可回测。` : ''
})

const yearOptions = computed(() =>
  (overview.value?.years ?? []).map((row) => ({
    label: row.as_of ? `${row.target_year}（as-of ${row.as_of}）` : String(row.target_year),
    value: Number(row.target_year),
  })),
)

const metricOptions = computed(() =>
  Object.entries(overview.value?.metrics_catalog ?? {}).map(([key, meta]) => ({
    label: meta.label ?? key,
    value: key,
  })),
)

const selectedYearMeta = computed(() => {
  const year = selectedYear.value
  if (year == null) return null
  return (overview.value?.years ?? []).find((row) => Number(row.target_year) === year) ?? null
})

const selectedMetricMeta = computed<MetricMeta | null>(() => {
  const key = selectedMetric.value
  if (!key) return null
  return overview.value?.metrics_catalog?.[key] ?? null
})

const columns = computed<DataTableColumns<QueryRow>>(() => {
  const fallbackUnit = table.value?.unit ?? selectedMetricMeta.value?.unit
  const cols: DataTableColumns<QueryRow> = []
  if (table.value?.mode === 'top') {
    cols.push({ title: '排名', key: 'rank', width: 64 })
  }
  cols.push(
    { title: '行业代码', key: 'industry_code', width: 88 },
    { title: '行业名称', key: 'industry_name' },
    {
      title: '指标值',
      key: 'value',
      render: (row: QueryRow) => formatMetricValue(row.value, row.unit ?? fallbackUnit),
    },
    {
      title: '有效 / 总样本',
      key: 'sample',
      render: (row: QueryRow) => `${row.n_effective ?? 0} / ${row.n_total ?? 0}`,
    },
    {
      title: 'null 原因',
      key: 'null_reason',
      render: (row: QueryRow) =>
        row.value == null ? (row.null_reason ?? '未提供原因') : '—',
    },
  )
  return cols
})

const visibleRows = computed(() => {
  const rows = table.value?.rows ?? []
  const keyword = industryFilter.value.trim().toLowerCase()
  if (!keyword) return rows
  return rows.filter(
    (row) =>
      row.industry_name.toLowerCase().includes(keyword) ||
      row.industry_code.toLowerCase().includes(keyword),
  )
})

const emptyText = computed(() =>
  industryFilter.value.trim()
    ? '没有符合行业过滤条件的行业；请清空或调整过滤词，或切换年份/指标。'
    : '该条件下没有可展示的行业行。',
)

const tableFootnote = computed(() => {
  const current = table.value
  if (!current) return ''
  const parts: string[] = []
  if (current.mode === 'top') {
    parts.push(`Top ${current.requested_top ?? current.n_returned ?? '—'}`)
  }
  if (current.n_considered != null) {
    parts.push(
      `候选 ${current.n_considered} 个（有值 ${current.n_with_value ?? 0}，空值 ${current.n_null ?? 0}）`,
    )
  }
  if (current.n_matched != null) parts.push(`匹配 ${current.n_matched}`)
  if (current.n_returned != null && current.mode === 'top') {
    parts.push(`返回 ${current.n_returned}`)
  }
  if (current.order) {
    const orderText =
      current.order === 'value_desc'
        ? '值降序'
        : current.order === 'value_asc'
          ? '值升序'
          : current.order
    parts.push(`排序 ${orderText}`)
  }
  return parts.join(' · ')
})

const summaryRuns = computed<SummaryRun[]>(() => {
  const runs = summary.value?.runs
  return Array.isArray(runs) ? runs : []
})

const summaryTrustBanner = computed(
  () =>
    summary.value?.trust?.banner ??
    '研究用近似 · 非 alpha · 非投资建议：回测结果为历史模拟/近似口径，不构成 alpha 或投资建议。',
)

// ─── 取数 ────────────────────────────────────────────────────────────────

function applyDefaults(data: OverviewResponse): void {
  const years = (data.years ?? [])
    .map((row) => Number(row.target_year))
    .filter((year) => Number.isFinite(year))
  if (selectedYear.value == null || !years.includes(selectedYear.value)) {
    selectedYear.value = years.length > 0 ? Math.max(...years) : null
  }
  const keys = Object.keys(data.metrics_catalog ?? {})
  if (!selectedMetric.value || !keys.includes(selectedMetric.value)) {
    selectedMetric.value = keys.includes('roic_nopat_median')
      ? 'roic_nopat_median'
      : (keys[0] ?? null)
  }
}

async function loadOverview(): Promise<void> {
  const gen = ++overviewGeneration
  overviewLoading.value = true
  overviewError.value = ''
  try {
    const resp = await axios.get<OverviewResponse>('/api/industry-research/overview', {
      timeout: 20_000,
    })
    if (gen !== overviewGeneration) return
    overview.value = resp.data
    applyDefaults(resp.data)
    void loadTable()
  } catch (error) {
    if (gen !== overviewGeneration) return
    overview.value = null
    overviewError.value = friendlyErrorMessage(error, '行业面板概览加载失败')
    selectedYear.value = null
    selectedMetric.value = null
    table.value = null
    tableError.value = ''
    tableLoading.value = false
    tableGeneration += 1
    tableController?.abort()
  } finally {
    if (gen === overviewGeneration) overviewLoading.value = false
  }
}

async function loadTable(): Promise<void> {
  if (selectedYear.value == null || !selectedMetric.value) return
  const gen = ++tableGeneration
  tableController?.abort()
  tableController = new AbortController()
  tableLoading.value = true
  tableError.value = ''
  table.value = null
  try {
    const params: Record<string, string | number> = {
      metric: selectedMetric.value,
      year: selectedYear.value,
    }
    if (topN.value !== 'all') {
      params.top = topN.value
    }
    const resp = await axios.get<QueryResponse>('/api/industry-research/query', {
      params,
      signal: tableController.signal,
      timeout: 20_000,
    })
    if (gen !== tableGeneration) return
    table.value = resp.data
  } catch (error) {
    if (axios.isCancel(error) || gen !== tableGeneration) return
    tableError.value = friendlyErrorMessage(error, '行业面板查询失败')
  } finally {
    if (gen === tableGeneration) tableLoading.value = false
  }
}

async function loadSummary(): Promise<void> {
  const gen = ++summaryGeneration
  summaryLoading.value = true
  summaryError.value = ''
  try {
    const resp = await axios.get<BacktestSummaryResponse>(
      '/api/industry-research/backtest-summary',
      { timeout: 20_000 },
    )
    if (gen !== summaryGeneration) return
    summary.value = resp.data
  } catch (error) {
    if (gen !== summaryGeneration) return
    summary.value = null
    summaryError.value = friendlyErrorMessage(error, '回测结果摘要加载失败')
  } finally {
    if (gen === summaryGeneration) summaryLoading.value = false
  }
}

function reloadOverview(): void {
  void loadOverview()
}

// ─── 控件回调（显式设置值后再取数，避免「新选择 + 旧数据」同时出现）──────────

function onYearChange(value: string | number | null): void {
  selectedYear.value = typeof value === 'number' ? value : null
  void loadTable()
}

function onMetricChange(value: string | number | null): void {
  selectedMetric.value = typeof value === 'string' ? value : null
  void loadTable()
}

function onTopNChange(value: string | number | null): void {
  topN.value = value === '5' || value === '10' ? value : 'all'
  void loadTable()
}

function rowKey(row: QueryRow): string {
  return `${row.year}-${row.industry_code}`
}

onMounted(() => {
  void loadOverview()
  void loadSummary()
})

onBeforeUnmount(() => {
  overviewGeneration += 1
  tableGeneration += 1
  summaryGeneration += 1
  tableController?.abort()
})
</script>

<template>
  <main class="page">
    <header class="page-head">
      <h1>行业研究</h1>
      <p class="page-sub">
        行业历史面板（逐期 as-of 动态行业成员的研究用近似）与回测结果摘要。只读页面：不写数据库、不改回测引擎。
      </p>
    </header>

    <NAlert
      type="warning"
      class="trust-banner"
      :show-icon="true"
      title="研究用近似 · 非官方认证 PIT · 不构成 alpha/投资建议"
    >
      <p v-if="overview?.trust_banner">{{ overview?.trust_banner }}</p>
      <p v-else>行业历史面板与回测摘要均仅用于研究/筛选；缺数一律显示为 null 并给出原因，不填 0。</p>
      <p v-if="overview" class="trust-flags">信任边界（来自面板产物）：{{ trustFlagsText }}</p>
      <p v-if="modeNote" class="mode-note">{{ modeNote }}</p>
    </NAlert>

    <section class="panel-section" aria-labelledby="industry-screen-title">
      <div class="section-head">
        <h2 id="industry-screen-title">行业历史筛选</h2>
        <button
          type="button"
          class="text-button"
          :disabled="overviewLoading"
          @click="reloadOverview"
        >
          刷新
        </button>
      </div>
      <p class="section-sub">
        按年份和指标查看全行业面板（单指标一表）；排序方向由指标方向决定：higher_better 值高在前、lower_better 值低在前，空值永远排最后。
      </p>

      <div v-if="overviewError" class="error-block">
        <NAlert type="error" :title="overviewError" :show-icon="true" />
        <NButton size="small" @click="reloadOverview">重试</NButton>
      </div>
      <div v-else-if="overviewLoading && !overview" class="loading-block" aria-label="正在加载行业面板概览">
        <NSkeleton text :repeat="3" />
      </div>
      <NEmpty v-else-if="!overview" description="暂无行业面板数据" />
      <template v-else>
        <div class="controls">
          <label class="control">
            <span class="control-label">目标年份</span>
            <NSelect
              :value="selectedYear"
              :options="yearOptions"
              size="small"
              placeholder="选择年份"
              @update:value="onYearChange"
            />
          </label>
          <label class="control control-wide">
            <span class="control-label">指标（{{ metricOptions.length }} 项）</span>
            <NSelect
              :value="selectedMetric"
              :options="metricOptions"
              size="small"
              filterable
              placeholder="选择指标"
              @update:value="onMetricChange"
            />
          </label>
          <label class="control">
            <span class="control-label">排名范围</span>
            <NSelect
              :value="topN"
              :options="TOP_OPTIONS"
              size="small"
              @update:value="onTopNChange"
            />
          </label>
          <label class="control control-wide">
            <span class="control-label">行业名称/代码过滤（仅过滤当前显示）</span>
            <NInput
              v-model:value="industryFilter"
              size="small"
              clearable
              placeholder="如 制造 / 房地产 / C"
            />
          </label>
        </div>

        <div v-if="selectedYearMeta" class="meta-line">
          <span>as-of {{ selectedYearMeta.as_of ?? '—' }}</span>
          <span v-if="selectedYearMeta.taxonomy">taxonomy {{ selectedYearMeta.taxonomy }}</span>
          <span v-if="selectedYearMeta.verdict">verdict {{ selectedYearMeta.verdict }}</span>
          <span v-if="selectedYearMeta.n_industries != null">
            {{ selectedYearMeta.n_industries }} 个行业
          </span>
        </div>
        <div v-if="selectedMetricMeta" class="metric-line">
          <span class="metric-id">{{ selectedMetric }}</span>
          <span v-if="selectedMetricMeta.dimension">{{ selectedMetricMeta.dimension }}</span>
          <span v-if="selectedMetricMeta.direction">方向 {{ selectedMetricMeta.direction }}</span>
          <span v-if="selectedMetricMeta.unit">单位 {{ selectedMetricMeta.unit }}</span>
          <p v-if="selectedMetricMeta.formula" class="metric-formula">
            {{ selectedMetricMeta.formula }}
          </p>
        </div>

        <div v-if="tableError" class="error-block">
          <NAlert type="error" :title="tableError" :show-icon="true" />
          <NButton size="small" @click="loadTable">重试</NButton>
        </div>
        <div v-else-if="tableLoading && !table" class="loading-block" aria-label="正在加载行业表">
          <NSkeleton text :repeat="3" />
        </div>
        <NEmpty v-else-if="!table" description="请选择年份与指标以查看行业面板" />
        <template v-else>
          <p v-if="tableFootnote" class="table-foot">{{ tableFootnote }}</p>
          <NEmpty v-if="visibleRows.length === 0" :description="emptyText" />
          <NDataTable
            v-else
            :columns="columns"
            :data="visibleRows"
            :row-key="rowKey"
            :bordered="false"
            size="small"
          />
          <p class="unit-note">
            单位：ratio 按百分比展示（0.10 = 10.00%）；x 为倍；percentile_0_100 为 0–100 分位；count 为年数；其余按 4 位小数。null 不填 0，空值原因见「null 原因」列。
          </p>
        </template>

        <details v-if="(overview?.limitations ?? []).length || (overview?.not_covered ?? []).length" class="boundary-details">
          <summary>局限与未覆盖（{{ (overview?.limitations ?? []).length }} 条局限 / {{ (overview?.not_covered ?? []).length }} 项未覆盖）</summary>
          <ul v-if="(overview?.not_covered ?? []).length" class="boundary-list">
            <li v-for="item in overview?.not_covered ?? []" :key="item.metric ?? item.label">
              <b>{{ item.label ?? item.metric }}</b>：{{ item.reason ?? '未覆盖' }}
            </li>
          </ul>
          <ul v-if="(overview?.limitations ?? []).length" class="boundary-list">
            <li v-for="(text, index) in overview?.limitations ?? []" :key="index">{{ text }}</li>
          </ul>
        </details>
      </template>
    </section>

    <section class="panel-section" aria-labelledby="backtest-summary-title">
      <div class="section-head">
        <h2 id="backtest-summary-title">回测结果摘要</h2>
        <button
          type="button"
          class="text-button"
          :disabled="summaryLoading"
          @click="loadSummary"
        >
          刷新
        </button>
      </div>
      <p class="section-sub">
        只读回测摘要文件（不写库）；缺失时显示「尚未生成」，页面不编造任何回测数字。回测为研究性历史模拟，不构成 alpha 或投资建议。
      </p>

      <div v-if="summaryError" class="error-block">
        <NAlert type="error" :title="summaryError" :show-icon="true" />
        <NButton size="small" @click="loadSummary">重试</NButton>
      </div>
      <NSpin v-else :show="summaryLoading">
        <div v-if="!summary && summaryLoading" class="loading-block" aria-label="正在加载回测结果摘要">
          <NSkeleton text :repeat="3" />
        </div>
        <NEmpty v-else-if="!summary" description="正在等待回测结果摘要…" />
        <template v-else>
          <NAlert
            v-if="!summary?.available"
            type="info"
            :show-icon="false"
            title="回测结果摘要尚未生成"
          >
            {{ summary?.message ?? '回测结果摘要尚未生成' }}。回测摘要生成后会在这里显示；本页不会编造回测数字。
          </NAlert>
          <template v-else>
            <NAlert type="warning" :show-icon="false" class="summary-trust">
              {{ summaryTrustBanner }}
            </NAlert>
            <div class="summary-meta">
              <span v-if="summary?.updated_at">更新于 {{ summary?.updated_at }}</span>
              <span v-if="summary?.schema">格式 {{ summary?.schema }}</span>
            </div>
            <p v-if="summary?.notes" class="summary-notes">{{ summary?.notes }}</p>
            <NEmpty v-if="summaryRuns.length === 0" description="摘要文件里暂无回测条目（runs 为空）" />
            <div v-else class="run-grid">
              <NCard
                v-for="run in summaryRuns"
                :key="run.key ?? run.label ?? 'run'"
                size="small"
                class="run-card"
              >
                <template #header>
                  <div class="run-head">
                    <span>
                      <span class="run-label">{{ run.label ?? run.key ?? '回测条目' }}</span>
                      <span v-if="run.key" class="run-key">{{ run.key }}</span>
                    </span>
                    <NTag :type="verdictType(run.verdict)" size="small" :bordered="false">
                      {{ run.verdict ?? '—' }}
                    </NTag>
                  </div>
                </template>
                <div class="run-counts">
                  <span v-for="item in countItems(run)" :key="item.key" class="count-chip">
                    <b>{{ item.key }}</b>{{ item.value }}
                  </span>
                </div>
                <ul v-if="highlightsOf(run).length" class="run-highlights">
                  <li v-for="(item, index) in highlightsOf(run)" :key="index">
                    {{ item.label ?? '要点' }}：{{ item.value ?? '—' }}
                  </li>
                </ul>
                <div v-if="reasonsOf(run).length" class="run-reason">
                  <NTag
                    v-for="code in reasonsOf(run)"
                    :key="code"
                    size="small"
                    :bordered="false"
                  >
                    {{ code }}
                  </NTag>
                </div>
                <p v-if="run.note" class="run-note">{{ run.note }}</p>
              </NCard>
            </div>
          </template>
        </template>
      </NSpin>
    </section>
  </main>
</template>

<style scoped>
.page {
  padding: 24px;
}
.page-head h1 {
  margin: 0 0 4px;
  font-size: 22px;
  color: var(--text-h);
}
.page-sub {
  margin: 0 0 16px;
  color: var(--text);
  font-size: 13px;
  line-height: 1.6;
}
.trust-banner {
  margin-bottom: 16px;
}
.trust-banner p {
  margin: 2px 0;
  font-size: 12px;
  line-height: 1.6;
}
.trust-flags {
  font-variant-numeric: tabular-nums;
}
.panel-section {
  margin-bottom: 24px;
  padding: 16px;
  border: 1px solid #e3efe6;
  border-radius: 10px;
  background: #fff;
}
.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.section-head h2 {
  margin: 0;
  font-size: 16px;
  color: var(--text-h);
}
.section-sub {
  margin: 6px 0 12px;
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
.text-button {
  border: 0;
  background: none;
  color: #57966d;
  cursor: pointer;
  font-size: 13px;
  padding: 4px;
}
.text-button:disabled {
  color: var(--text);
  cursor: default;
}
.controls {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  align-items: end;
  margin-bottom: 10px;
}
.control {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.control-label {
  font-size: 12px;
  color: var(--text);
}
.control :deep(.n-select) {
  width: 100%;
}
@media (max-width: 1000px) {
  .controls {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 640px) {
  .controls {
    grid-template-columns: 1fr;
  }
}
.meta-line,
.metric-line {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  color: var(--text);
  font-size: 12px;
  margin-bottom: 6px;
  line-height: 1.6;
}
.metric-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  color: var(--text-h);
}
.metric-formula {
  flex-basis: 100%;
  margin: 2px 0 0;
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
.loading-block {
  padding: 12px 0;
}
.error-block {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  margin: 8px 0;
}
.table-foot {
  margin: 0 0 8px;
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
.unit-note {
  margin: 8px 0 0;
  color: var(--text);
  font-size: 11px;
  line-height: 1.6;
}
.boundary-details {
  margin-top: 12px;
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
.boundary-details summary {
  cursor: pointer;
  color: var(--text-h);
}
.boundary-list {
  margin: 6px 0 0;
  padding-left: 18px;
}
.summary-trust {
  margin-bottom: 8px;
}
.summary-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  color: var(--text);
  font-size: 12px;
  margin: 8px 0;
}
.summary-notes {
  margin: 4px 0 12px;
  color: var(--text);
  font-size: 13px;
  line-height: 1.6;
}
.run-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
@media (max-width: 900px) {
  .run-grid {
    grid-template-columns: 1fr;
  }
}
.run-card {
  height: 100%;
}
.run-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.run-label {
  font-weight: 700;
  color: var(--text-h);
}
.run-key {
  margin-left: 6px;
  color: var(--text);
  font-size: 11px;
}
.run-counts {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}
.count-chip {
  padding: 2px 8px;
  border-radius: 6px;
  background: #f4f8f5;
  color: var(--text);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.count-chip b {
  margin-right: 4px;
  color: var(--text-h);
}
.run-highlights {
  margin: 4px 0 8px;
  padding-left: 18px;
  color: var(--text-h);
  font-size: 13px;
  line-height: 1.6;
}
.run-reason {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}
.run-note {
  margin: 6px 0 0;
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
</style>
