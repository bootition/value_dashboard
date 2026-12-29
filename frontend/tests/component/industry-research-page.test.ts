/**
 * 行业研究页行为测试（2026-12-29 Web 接入）
 *
 * 覆盖：
 * 1. 信任横幅（研究用近似 / 非官方认证 PIT / 不构成 alpha/投资建议）与控制台/API 的
 *    信任 flag、mode A 逐期 as-of 说明来自 overview，不在前端另写一套；
 * 2. 默认选最新年份 + 默认指标，并按 `{ metric, year }` 调用 `/query`；
 * 3. 表格展示指标值（ratio 按百分比）、有效/总样本、null 原因；Top N 选择带 top 参数重新查询；
 * 4. 回测摘要缺失（available=false）显示「尚未生成」且不出现 runs 内容；可用时展示
 *    label/verdict/counts/highlights/reason_codes/notes/trust；
 * 5. overview 503 时显示后端中文 message 与「重试」，不请求表格、不展示伪造行业行。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { NSelect } from 'naive-ui'

vi.mock('axios', () => {
  const mock = {
    get: vi.fn(),
    isAxiosError: (e: unknown) => (e as { isAxiosError?: boolean })?.isAxiosError === true,
    isCancel: () => false,
  }
  return { default: mock, isAxiosError: mock.isAxiosError, isCancel: mock.isCancel }
})

import axios from 'axios'
import type { Mock } from 'vitest'
import IndustryResearchPage from '../../src/views/IndustryResearchPage.vue'

function overviewPayload() {
  return {
    schema_version: 'industry_screen_query_v1',
    mode: 'overview',
    panel_mode: 'A',
    trust_banner:
      '研究用近似 · 非官方认证 PIT：行业分类按法定披露日/年报可见代理，财务按原报原值优先清洗；仅行业层面研究/筛选，不构成 alpha 或投资建议',
    trust: {
      level: 'research_approximate',
      banner:
        '研究用近似 · 非官方认证 PIT：行业分类按法定披露日/年报可见代理，仅行业层面研究/筛选，不构成 alpha 或投资建议',
      official_certified: false,
      pit_claimed: false,
      backtest_eligible: false,
      alpha_claimed: false,
      investment_advice: false,
    },
    artifact: { artifact_id: 'fixture_A', schema_version: 'industry_history_v1' },
    scope: { mode: 'A', membership: 'asof', metric_count: 2 },
    years: [
      {
        target_year: 2023,
        as_of: '2024-05-06',
        taxonomy: 'csrc_2012',
        mode: 'A',
        verdict: 'PARTIAL',
        n_industries: 2,
      },
      {
        target_year: 2024,
        as_of: '2025-05-06',
        taxonomy: 'capco_association',
        mode: 'A',
        verdict: 'PARTIAL',
        n_industries: 2,
      },
    ],
    metrics_catalog: {
      roic_nopat_median: {
        label: '行业 ROIC(NOPAT) 中位数',
        short: 'ROIC中位',
        unit: 'ratio',
        dimension: '1_盈利与分布',
        direction: 'higher_better',
        formula: '目标年各成员 roic_nopat 的中位数',
      },
      new_metric: {
        label: '新指标示例',
        unit: 'percentile_0_100',
        dimension: '5_长周期结果与对齐',
        direction: 'neutral',
      },
    },
    not_covered: [{ metric: 'whole_industry_market_share', label: '全行业市场份额', reason: '不可得' }],
    limitations: ['研究用近似 / 非官方认证 PIT；不可回测。'],
  }
}

function queryPayload() {
  return {
    schema_version: 'industry_screen_query_v1',
    mode: 'metric',
    metric: 'roic_nopat_median',
    metric_meta: {
      label: '行业 ROIC(NOPAT) 中位数',
      unit: 'ratio',
      dimension: '1_盈利与分布',
      direction: 'higher_better',
    },
    year: 2024,
    order: 'value_desc',
    direction: 'higher_better',
    unit: 'ratio',
    n_considered: 2,
    n_with_value: 1,
    n_null: 1,
    n_matched: 2,
    rows: [
      {
        year: 2024,
        as_of: '2025-05-06',
        code: 'C',
        industry_code: 'C',
        industry_name: '制造业',
        name: '制造业',
        value: 0.15,
        unit: 'ratio',
        n_effective: 105,
        n_total: 105,
        null_reason: null,
        status: 'ok',
      },
      {
        year: 2024,
        as_of: '2025-05-06',
        code: 'K',
        industry_code: 'K',
        industry_name: '房地产业',
        name: '房地产业',
        value: null,
        unit: 'ratio',
        n_effective: 0,
        n_total: 90,
        null_reason: 'no_effective_roic',
        status: 'uncomputable',
      },
    ],
  }
}

function summaryPayload() {
  return {
    available: true,
    schema: 'backtest_results_summary_v1',
    updated_at: '2026-12-29T20:00:00+08:00',
    notes: '回测为研究性历史模拟；不构成 alpha。',
    runs: [
      {
        key: 'longhold_5y',
        label: '5年持有近似',
        verdict: 'PARTIAL',
        reason_codes: ['no_walk_forward_split', 'delist_unprovable_gap'],
        counts: { A: 3, B: 12, U: 4, E: 1 },
        highlights: [{ label: 'lift中位', value: '1.20' }],
        note: '含成本/滑点近似；缺失不当可信。',
      },
    ],
    trust: {
      level: 'research_approximate',
      banner: '研究用近似 · 非 alpha · 非投资建议：回测结果为历史模拟/近似口径，不构成 alpha 或投资建议',
      official_certified: false,
      pit_claimed: false,
      alpha_claimed: false,
      investment_advice: false,
    },
  }
}

function mockApi(
  options: {
    overview?: unknown
    query?: unknown
    summary?: unknown
    overviewError?: unknown
  } = {},
) {
  const get = axios.get as Mock
  get.mockImplementation((url: string) => {
    if (url === '/api/industry-research/overview') {
      if (options.overviewError) return Promise.reject(options.overviewError)
      return Promise.resolve({ data: options.overview ?? overviewPayload() })
    }
    if (url === '/api/industry-research/query') {
      return Promise.resolve({ data: options.query ?? queryPayload() })
    }
    if (url === '/api/industry-research/backtest-summary') {
      return Promise.resolve({ data: options.summary ?? summaryPayload() })
    }
    return Promise.reject(new Error(`unexpected url: ${url}`))
  })
}

describe('IndustryResearchPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('展示信任边界、默认年份/指标的全行业表与回测摘要', async () => {
    mockApi()
    const wrapper = mount(IndustryResearchPage)
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    // 信任横幅与 mode A 说明来自 overview（不是前端凭空写）
    expect(text).toContain('研究用近似 · 非官方认证 PIT · 不构成 alpha/投资建议')
    expect(text).toContain('非官方认证 PIT：行业分类按法定披露日/年报可见代理')
    expect(text).toContain('official_certified=false')
    expect(text).toContain('pit_claimed=false')
    expect(text).toContain('backtest_eligible=false')
    expect(text).toContain('alpha_claimed=false')
    expect(text).toContain('investment_advice=false')
    expect(text).toContain('mode A · 逐期 as-of 动态行业成员（未认证近似）')

    // 表格：值/样本/null 原因；null 显示 — 而不是 0
    expect(text).toContain('制造业')
    expect(text).toContain('房地产业')
    expect(text).toContain('15.00%')
    expect(text).toContain('105 / 105')
    expect(text).toContain('0 / 90')
    expect(text).toContain('no_effective_roic')
    expect(text).toContain('as-of 2025-05-06')

    // 回测摘要：label/verdict/counts/highlights/reason_codes/note/notes/trust
    expect(text).toContain('5年持有近似')
    expect(text).toContain('PARTIAL')
    expect(text).toContain('lift中位：1.20')
    expect(text).toContain('no_walk_forward_split')
    expect(text).toContain('含成本/滑点近似；缺失不当可信。')
    expect(text).toContain('回测为研究性历史模拟；不构成 alpha。')
    expect(text).toContain('不构成 alpha 或投资建议')
    expect(text).toContain('A3')
    expect(text).toContain('B12')
    expect(text).toContain('U4')
    expect(text).toContain('E1')

    // 默认：最新年份 2024 + 默认指标 roic_nopat_median；全部时排序不带 top。
    const queryCalls = (axios.get as Mock).mock.calls.filter(
      (call) => call[0] === '/api/industry-research/query',
    )
    expect(queryCalls.length).toBe(1)
    expect(queryCalls[0][1]).toEqual(
      expect.objectContaining({
        params: { metric: 'roic_nopat_median', year: 2024 },
      }),
    )
    wrapper.unmount()
  })

  it('选择 Top 5 时带 top 参数重新查询', async () => {
    mockApi()
    const wrapper = mount(IndustryResearchPage)
    await flushPromises()
    await flushPromises()

    const selects = wrapper.findAllComponents(NSelect)
    // 控件顺序：[目标年份, 指标, 排名范围]；emit 走与用户选择相同的 update:value 通路。
    expect(selects.length).toBe(3)
    selects[2].vm.$emit('update:value', '5')
    await flushPromises()
    await flushPromises()

    const queryCalls = (axios.get as Mock).mock.calls.filter(
      (call) => call[0] === '/api/industry-research/query',
    )
    expect(queryCalls.length).toBe(2)
    expect(queryCalls[1][1]).toEqual(
      expect.objectContaining({
        params: { metric: 'roic_nopat_median', year: 2024, top: '5' },
      }),
    )
    wrapper.unmount()
  })

  it('回测摘要尚未生成时显示提示而不编造数字', async () => {
    mockApi({
      summary: {
        available: false,
        message: '回测结果摘要尚未生成',
        trust: { banner: '研究用近似 · 非 alpha · 非投资建议' },
      },
    })
    const wrapper = mount(IndustryResearchPage)
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('回测结果摘要尚未生成')
    expect(text).toContain('本页不会编造回测数字')
    expect(text).not.toContain('5年持有近似')
    expect(text).not.toContain('lift中位')
    expect(text).not.toContain('no_walk_forward_split')
    expect(text).not.toContain('含成本/滑点近似')
    wrapper.unmount()
  })

  it('面板产物缺失时显示后端可读错误并可重试，不请求表格', async () => {
    const missingError = {
      isAxiosError: true,
      response: {
        status: 503,
        data: {
          detail: {
            reason: 'industry_artifact_not_built',
            message:
              '行业面板产物尚未构建：请先运行行业筛选构建命令（带 --build 参数），或把产物路径环境变量指向已有产物后刷新页面',
          },
        },
      },
    }
    mockApi({ overviewError: missingError })
    const wrapper = mount(IndustryResearchPage)
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('行业面板产物尚未构建')
    expect(text).toContain('--build')
    expect(text).toContain('重试')
    expect(text).not.toContain('制造业')
    expect(text).not.toContain('15.00%')
    const queryCalls = (axios.get as Mock).mock.calls.filter(
      (call) => call[0] === '/api/industry-research/query',
    )
    expect(queryCalls.length).toBe(0)
    wrapper.unmount()
  })
})
