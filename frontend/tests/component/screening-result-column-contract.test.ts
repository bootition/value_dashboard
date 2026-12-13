import { computed, h, reactive, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import axios from 'axios'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { NDialogProvider, NMessageProvider } from 'naive-ui'
import ScreeningPage from '../../src/views/ScreeningPage.vue'
import { resetScreeningSession } from '../../src/stores/screening-session.ts'
import { encodeResultColumn, useScreeningColumns } from '../../src/composables/useScreeningColumns.ts'
import { useScreeningDraft } from '../../src/composables/useScreeningDraft.ts'
import { useScreeningRules } from '../../src/composables/useScreeningRules.ts'
import type { ResultColumn } from '../../src/types/screening.ts'

vi.mock('axios', () => {
  const mock = {
    get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(),
    isAxiosError: (error: unknown) => (error as { isAxiosError?: boolean })?.isAxiosError === true,
  }
  return { default: mock, ...mock }
})

const COLUMNS: ResultColumn[] = [
  'stock_code',
  { field: 'pe_ttm', rank_mode: 'market_rank' },
  { field: 'revenue_cagr', cagr_years: 5 },
]
const EXPECTED_REQUEST = JSON.parse(JSON.stringify(COLUMNS)) as ResultColumn[]

function fixture() {
  const cols = useScreeningColumns({
    indicators: ref([]),
    rankModes: ref([]),
    indicatorOptions: computed(() => []),
  })
  const ruleTree = reactive({ id: 'root', logic: 'AND' as const, rules: [] })
  const rules = useScreeningRules({
    ruleTree,
    selectedResultColumns: cols.selectedResultColumns,
    defaultResultColumns: ['stock_code'],
    selectedColumnsForRequest: cols.selectedColumnsForRequest,
    syncEditorSnapshot: vi.fn(),
    hasUnsavedEdits: () => false,
    notify: { warning: vi.fn(), success: vi.fn(), error: vi.fn() },
    dialog: { warning: vi.fn() },
  })
  return { cols, rules }
}

describe('reports/211 ResultColumn 保存-读取-恢复-再运行', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    resetScreeningSession()
    vi.mocked(axios.put).mockResolvedValue({ data: { revision: 1 } })
  })

  it('GET rules 对象列经真实规则和列 composable 恢复后可无损再运行', async () => {
    vi.mocked(axios.get).mockResolvedValue({ data: { rules: [{
      id: 4, name: '对象列', version: 1, rule_json: {
        conditions: { logic: 'AND', rules: [] }, columns: COLUMNS,
      }, locked_indicators: {}, status: 'saved', created_at: 'now',
    }] } })
    const { cols, rules } = fixture()
    await rules.loadSavedRules()
    rules.loadRule(4)
    expect(cols.selectedResultColumns.value).toEqual(COLUMNS.map(encodeResultColumn))
    const request = cols.selectedColumnsForRequest()
    expect(request).toEqual(EXPECTED_REQUEST)
    expect(new URLSearchParams({ columns: JSON.stringify(request) }).get('columns'))
      .toBe(JSON.stringify(EXPECTED_REQUEST))
    vi.mocked(axios.put).mockResolvedValue({ data: { rule_id: 4, version: 2 } })
    await rules.updateRuleInPlace()
    expect(vi.mocked(axios.put).mock.calls[0]?.[1]).toMatchObject({
      rule_json: { columns: EXPECTED_REQUEST }, expected_version: 1,
    })
    expect(rules.activeRule.value?.rule_json.columns).toEqual(EXPECTED_REQUEST)
  })

  it('草稿中的对象列复用同一编码器，字符串列也不改变', async () => {
    const { cols } = fixture()
    vi.mocked(axios.get).mockResolvedValue({ data: {
      draft: { conditions: { logic: 'AND', rules: [] }, result_columns: COLUMNS },
      revision: 3,
    } })
    const draft = useScreeningDraft({
      ruleTree: reactive({ id: 'root', logic: 'AND', rules: [] }),
      basePool: reactive({ exclude_st: false, exclude_suspended: false, min_listing_years: 1 }),
      strictOnly: ref(false),
      selectedResultColumns: cols.selectedResultColumns,
      defaultResultColumns: ['stock_code'],
      encodeResultColumn,
      notify: { warning: vi.fn(), success: vi.fn(), error: vi.fn() },
    })
    await draft.restoreDraft()
    expect(draft.draftPayload().result_columns).toEqual(COLUMNS.map(encodeResultColumn))
    expect(cols.selectedColumnsForRequest()).toEqual(EXPECTED_REQUEST)
  })

  it('真实 ScreeningPage 加载对象列后点击运行，实际 POST 保留全部参数', async () => {
    vi.mocked(axios.get).mockImplementation((url: string) => {
      if (url === '/api/screening/rules') return Promise.resolve({ data: { rules: [{
        id: 4, name: '对象列', version: 1,
        rule_json: { conditions: { logic: 'AND', rules: [] }, columns: COLUMNS },
        locked_indicators: {}, status: 'saved', created_at: 'now',
      }] } })
      if (url === '/api/screening/indicators') return Promise.resolve({
        data: { indicators: [{ name: 'pe_ttm', rankable: true }], count: 1 },
      })
      if (url === '/api/data-status/summary') return Promise.resolve({
        data: { data_quality: { warning_codes: [], minimum_data_readiness: { ready: true } } },
      })
      if (url === '/api/data-status/auto-update') return Promise.resolve({
        data: { state: 'enabled', current_stage: 'finished' },
      })
      return Promise.resolve({ data: { draft: null, revision: 0 } })
    })
    vi.mocked(axios.post).mockResolvedValue({ data: {
      results: [{ stock_code: '000001', name: 'A', pe_ttm_market_rank: 2, revenue_cagr5: 0.3 }],
      total: 1, execution_time_ms: 5, base_pool_size: 2, data_date: '2025-12-31', run_id: 'run-object',
    } })
    const router = createRouter({ history: createMemoryHistory(), routes: [] })
    const wrapper = mount(NDialogProvider, {
      slots: { default: () => h(NMessageProvider, null, { default: () => h(ScreeningPage) }) },
      global: { plugins: [router] },
    })
    try {
      await flushPromises()
      const ruleSelect = wrapper.findComponent({ name: 'Select' })
      expect(ruleSelect.exists()).toBe(true)
      await ruleSelect.vm.$emit('update:value', 4)
      await flushPromises()
      const runButton = wrapper.findAll('button').find(button => button.text().includes('运行筛选'))
      expect(runButton).toBeTruthy()
      await runButton!.trigger('click')
      await flushPromises()
      const calls = vi.mocked(axios.post).mock.calls.filter(([url]) => url === '/api/screening/run')
      expect(calls).toHaveLength(1)
      expect(calls[0]?.[1]).toMatchObject({ rule_id: 4, rule_version: 1, columns: EXPECTED_REQUEST })
    } finally {
      wrapper.unmount()
    }
  })
})
