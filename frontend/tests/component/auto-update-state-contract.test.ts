import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { NAlert, NMessageProvider, NTag } from 'naive-ui'
import { h } from 'vue'
import type { Mock } from 'vitest'
import axios from 'axios'
import DataStatusPage from '../../src/views/DataStatusPage.vue'
import { updateStepStatusLabel } from '../../src/helpers/auto-update-progress.ts'

vi.mock('axios', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
    isAxiosError: (error: unknown) => (error as { isAxiosError?: boolean })?.isAxiosError === true,
  },
}))

const SUMMARY = {
  stock_count: 10, price_raw_count: 10, price_qfq_count: 10,
  balance_sheet_count: 10, income_statement_count: 10, cash_flow_count: 10,
  indicator_snapshot_count: 10, csrc_industry_count: 10, retry_count: 0, missing_count: 0,
  last_update: '2026-12-13T01:00:00+00:00',
  data_quality: {
    warning_codes: [],
    minimum_data_readiness: { ready: true, checking: false },
    dates: {
      price: '2026-12-12',
      balance_sheet: { latest_complete: '2026-09-30' },
      income_statement: { latest_complete: '2026-09-30' },
      cash_flow: { latest_complete: '2026-09-30' },
      indicator_snapshot: { latest_complete: '2026-09-30', calculated_at: null },
    },
  },
}

function mountPage() {
  return mount(NMessageProvider, { slots: { default: () => h(DataStatusPage) } })
}

function mockSummary(payload: object) {
  const get = axios.get as Mock
  const base = get.getMockImplementation()!
  get.mockImplementation((url: string) =>
    url === '/api/data-status/summary' ? Promise.resolve({ data: payload }) : base(url),
  )
}

function alertType(wrapper: ReturnType<typeof mountPage>, id: string) {
  const title = id === 'data-health-alert' ? '业务数据健康：' : '服务值守：'
  const alert = wrapper.findAllComponents(NAlert).find((candidate) => candidate.text().includes(title))
  return alert?.props('type')
}

const UNKNOWN_DATA_HEALTH = {
  schema_version: 1,
  status: 'unknown',
  catch_up_status: 'unknown',
  checked_at: null,
  target_date: null,
  active_count: null,
  raw: null,
  qfq: null,
  lagging: null,
  retry: null,
  pending: null,
  last_caught_up_at: null,
  errors: ['no_persisted_evidence'],
}

describe('自动更新状态与业务数据健康契约（reports/211 §2.3/§6）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    ;(axios.get as Mock).mockImplementation((url: string) => {
      if (url === '/api/data-status/summary') return Promise.resolve({ data: SUMMARY })
      if (url === '/api/data-status/auto-update') {
        return Promise.resolve({ data: {
          state: 'finished', enabled: true, paused: false, current_stage: 'finished',
          progress: {
            phase: 'done', status: 'success',
            steps: { hk_prices: 'up_to_date', retries: 'success_with_retries', prices: 'custom_done' },
          },
          last_error: null, last_success_at: '2026-12-13T01:00:00+00:00',
          latest_job: { id: 1, status: 'success' },
        } })
      }
      return Promise.resolve({ data: { count: 0, items: [] } })
    })
  })

  it('登记终态有明确中文，未登记自定义状态仍诚实显示未知', () => {
    expect(updateStepStatusLabel('up_to_date')).toBe('已是最新')
    expect(updateStepStatusLabel(' SUCCESS_WITH_RETRIES ')).toBe('完成（含待重试）')
    expect(updateStepStatusLabel('rejected')).toBe('已拒绝')
    expect(updateStepStatusLabel('error')).toBe('失败')
    expect(updateStepStatusLabel('custom_done')).toBe('未知状态')
  })

  it('待重试不复用健康绿，未知自定义状态也绝不能默认绿色', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const tags = wrapper.findAllComponents(NTag)
    const typeOf = (needle: string) => tags.find((tag) => tag.text().includes(needle))?.props('type')

    expect(wrapper.text()).toContain('港股行情·已是最新')
    expect(wrapper.text()).toContain('重试失败数据·完成（含待重试）')
    expect(wrapper.text()).toContain('更新股票价格·未知状态')
    expect(typeOf('港股行情')).toBe('success')
    expect(typeOf('重试失败数据')).toBe('warning')
    expect(typeOf('更新股票价格')).toBe('warning')
    expect(wrapper.find('#update-data-catchup-notice').text()).toContain('轮次已结束，数据仍待追平')
    expect(wrapper.text()).toContain('数据可研究')
    wrapper.unmount()
  })

  it('旧 SUMMARY 整体缺少 data_health/watchdog 时，两块均显示未知和 warning', async () => {
    expect(SUMMARY).not.toHaveProperty('data_health')
    expect(SUMMARY).not.toHaveProperty('watchdog')
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('#data-health-alert').text()).toContain('业务健康未知')
    expect(wrapper.find('#data-health-alert').text()).toContain('尚无持久化数据水位证据')
    expect(wrapper.find('#data-health-alert').text()).toContain('追平状态：未知')
    expect(wrapper.find('#watchdog-health-alert').text()).toContain('当前值守健康未知')
    expect(alertType(wrapper, 'data-health-alert')).toBe('warning')
    expect(alertType(wrapper, 'watchdog-health-alert')).toBe('warning')
    wrapper.unmount()
  })

  it('真实 data_health 待追平与进程成功、正常值守分别展示', async () => {
    mockSummary({
      ...SUMMARY,
      data_health: {
        schema_version: 1,
        status: 'degraded', catch_up_status: 'pending', checked_at: '2026-12-13T12:20:00+08:00',
        target_date: '2026-12-11', active_count: 5575,
        raw: { latest_date: '2026-12-11', current_count: 5575, lagging_count: 0 },
        qfq: { latest_date: '2026-12-10', current_count: 5480, lagging_count: 95 },
        lagging: { stock_count: 95, raw_codes: [], qfq_codes: ['000001'], limit: 20, truncated: true },
        retry: { pending_count: 1, due_count: 1, price_pending_count: 1 },
        pending: true, last_caught_up_at: '2026-12-12T16:10:00+08:00', errors: [],
      },
      watchdog: {
        status: 'healthy', stale: false, error: null, check_at: '2026-12-13 12:19:00', age_seconds: 60,
        last_report: {
          schema_version: 1, check_at: '2026-12-13 12:19:00', health: 'healthy', issues: [],
          action: null, source: 'watch_service.py',
        },
      },
    })
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('#data-health-alert').text()).toContain('数据仍待追平')
    expect(wrapper.find('#data-health-alert').text()).toContain('持久化数据水位与待办事实')
    expect(wrapper.find('#data-health-alert').text()).toContain('95')
    expect(wrapper.find('#data-health-alert').text()).toContain('2026-12-12T16:10:00+08:00')
    expect(alertType(wrapper, 'data-health-alert')).toBe('warning')
    expect(wrapper.find('#update-data-catchup-notice').text()).toContain('轮次已结束')
    expect(wrapper.find('#watchdog-health-alert').text()).toContain('当前值守检查正常')
    expect(alertType(wrapper, 'watchdog-health-alert')).toBe('success')
    wrapper.unmount()
  })

  it('陈旧 healthy 报告必须降级为未知，同时保留报告时间与历史异常', async () => {
    mockSummary({
      ...SUMMARY,
      data_health: UNKNOWN_DATA_HEALTH,
      watchdog: {
        status: 'unknown', stale: true, error: 'stale_report',
        check_at: '2026-12-13 11:00:00', age_seconds: 4800,
        last_report: {
          schema_version: 1, check_at: '2026-12-13 11:00:00', health: 'healthy',
          issues: [{ name: 'heartbeat', status: 'FAIL', message: '心跳长时间未落盘', evidence: {} }],
          action: 'restart-failed', source: 'watch_service.py',
        },
      },
    })
    const wrapper = mountPage()
    await flushPromises()
    const dataAlert = wrapper.find('#data-health-alert')
    const watchdogAlert = wrapper.find('#watchdog-health-alert')

    expect(dataAlert.text()).toContain('业务健康未知')
    expect(dataAlert.text()).toContain('尚无持久化数据水位证据')
    expect(dataAlert.text()).toContain('尚无追平证据')
    expect(alertType(wrapper, 'data-health-alert')).toBe('warning')
    expect(watchdogAlert.text()).toContain('当前值守健康未知')
    expect(watchdogAlert.text()).toContain('旧的健康结论已失效')
    expect(watchdogAlert.text()).toContain('2026-12-13 11:00:00')
    expect(watchdogAlert.text()).toContain('陈旧报告中的异常')
    expect(watchdogAlert.text()).toContain('心跳长时间未落盘')
    expect(watchdogAlert.text()).toContain('值守尝试重启服务失败')
    expect(watchdogAlert.text()).not.toContain('当前值守检查正常')
    expect(alertType(wrapper, 'watchdog-health-alert')).toBe('warning')
    wrapper.unmount()
  })

  it.each([
    'report_missing',
    'invalid_json',
    'invalid_report',
    'unsupported_schema_version',
    'read_failed',
  ])('loader 返回 %s 的真实降级契约必须显示未知且无绿色', async (error) => {
    mockSummary({
      ...SUMMARY,
      data_health: UNKNOWN_DATA_HEALTH,
      watchdog: {
        // update_health.py::read_watchdog_latest 对以上情形的共同返回形状。
        // 与 stale_report 分开：这些情况 stale=null，且不保留 last_report。
        status: 'unknown', stale: null, error, check_at: null, age_seconds: null, last_report: null,
      },
    })
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('#watchdog-health-alert').text()).toContain('当前值守健康未知')
    expect(wrapper.find('#watchdog-health-alert').text()).toContain('报告时间：未知')
    expect(wrapper.find('#watchdog-issues').exists()).toBe(false)
    expect(alertType(wrapper, 'watchdog-health-alert')).toBe('warning')
    wrapper.unmount()
  })

  it('健壮性补充：非契约的 healthy + error 矛盾输入也不能 fail open', async () => {
    mockSummary({
      ...SUMMARY,
      data_health: UNKNOWN_DATA_HEALTH,
      watchdog: {
        // 这是刻意超出后端契约的对抗测试，不替代上一组真实 loader 契约。
        status: 'healthy', stale: false, error: 'read_failed',
        check_at: null, age_seconds: null, last_report: null,
      },
    })
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('#watchdog-health-alert').text()).toContain('当前值守健康未知')
    expect(alertType(wrapper, 'watchdog-health-alert')).toBe('warning')
    wrapper.unmount()
  })
})
