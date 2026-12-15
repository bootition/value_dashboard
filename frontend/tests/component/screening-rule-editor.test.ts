import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import ScreeningRuleEditor from '../../src/components/ScreeningRuleEditor.vue'
import type { ScreeningRuleNode } from '../../src/types/screening.ts'

const indicatorOptions = [
  { label: '市盈率 PE-TTM', value: 'pe_ttm' },
  { label: '净资产收益率 ROE', value: 'roe' },
]

const opOptions = [
  { label: '低于', value: '<' },
  { label: '高于', value: '>' },
]

type Logic = ScreeningRuleNode['logic']

interface LogicCopy {
  title: string
  description: string
  connector: string
}

// 根组（isRoot=true）与嵌套组（isRoot=false）共用同一套条件/连接词语义，
// 但标题必须按层级区分：根的“满足任意一个条件”不能出现在组内。
const ROOT_COPY: Record<Logic, LogicCopy> = {
  AND: {
    title: '同时满足全部条件',
    description: '每一条都通过，股票才会进入结果。',
    connector: '并且',
  },
  OR: {
    title: '满足任意一个条件',
    description: '只要通过其中一条，股票就会进入结果。',
    connector: '或者',
  },
}

const NESTED_COPY: Record<Logic, LogicCopy> = {
  AND: {
    title: '组内条件全部成立',
    description: '每一条都通过，股票才会进入结果。',
    connector: '并且',
  },
  OR: {
    title: '组内任一条件成立',
    description: '只要通过其中一条，股票就会进入结果。',
    connector: '或者',
  },
}

function mountEditor(node: ScreeningRuleNode) {
  return mount(ScreeningRuleEditor, {
    props: {
      node,
      depth: 1,
      maxDepth: 3,
      maxConditions: 20,
      isRoot: true,
      indicatorOptions,
      opOptions,
    },
  })
}

type EditorWrapper = ReturnType<typeof mountEditor>

function nestedScope(wrapper: EditorWrapper) {
  const nested = wrapper.find('.rule-sheet--nested')
  expect(nested.exists(), '缺少嵌套条件组').toBe(true)
  return nested
}

// 根 wrapper 的 DOM 查询会穿透到嵌套子组；断言/点击都必须只落在本组件自己的 header、
// 自己的条件序列上，否则会把子组的文案或“或者”连接词当成根的。
type LogicScope = EditorWrapper | ReturnType<typeof nestedScope>

function childWithClass(parent: Element, className: string): Element | null {
  return Array.from(parent.children).find((child) => child.classList.contains(className)) ?? null
}

/** 只取本组件自己的连接词；嵌套子组的 `.logic-connector` 在更深的序列里。 */
function ownConnectors(sheet: Element): string[] {
  const sequence = childWithClass(sheet, 'rule-sequence')
  if (!sequence) return []
  return Array.from(sequence.children)
    .filter((child) => child.classList.contains('logic-connector'))
    .map((child) => child.textContent?.trim() ?? '')
}

/** 本组件 header 里的两个逻辑按钮（真实 <button type=button role=radio>），不混入子组按钮。 */
function ownLogicButtons(scope: LogicScope) {
  const header = childWithClass(scope.element, 'logic-statement')
  if (!header) throw new Error('缺少逻辑语句 header')
  const buttons = scope.findAll('.logic-switch button').filter(
    (button) => button.element.closest('.logic-statement') === header,
  )
  expect(buttons, '逻辑切换按钮应有 2 个').toHaveLength(2)
  return buttons
}

/** 用 Vue Test Utils 的 trigger 触发真实 click，走组件绑定的 setLogic，而不是直接改数据。 */
async function clickLogic(scope: LogicScope, index: 0 | 1): Promise<void> {
  await ownLogicButtons(scope)[index]!.trigger('click')
}

/** 一次校验：按钮 aria-checked / active、根或组内文案、本序列连接词，全部来自同一逻辑值。 */
function expectLogicUi(
  sheet: Element,
  copy: LogicCopy,
  options: { isRoot: boolean; logic: Logic; connectors: string[] },
): void {
  const header = childWithClass(sheet, 'logic-statement')
  expect(header, '缺少逻辑语句 header').not.toBeNull()
  expect(header!.querySelector('.logic-copy strong')?.textContent?.trim()).toBe(copy.title)
  expect(header!.querySelector('.logic-copy p')?.textContent?.trim()).toBe(copy.description)

  const group = header!.querySelector('.logic-switch')
  expect(group?.getAttribute('role')).toBe('radiogroup')
  expect(group?.getAttribute('aria-label')).toBe(options.isRoot ? '筛选匹配方式' : '条件组匹配方式')

  const buttons = Array.from(header!.querySelectorAll('.logic-switch button'))
  expect(buttons).toHaveLength(2)
  expect(buttons[0]!.getAttribute('type')).toBe('button')
  expect(buttons[0]!.getAttribute('role')).toBe('radio')
  expect(buttons[0]!.textContent?.trim()).toBe('全部成立')
  expect(buttons[1]!.textContent?.trim()).toBe('任一成立')

  const expectsAnd = options.logic === 'AND'
  expect(buttons[0]!.getAttribute('aria-checked')).toBe(expectsAnd ? 'true' : 'false')
  expect(buttons[1]!.getAttribute('aria-checked')).toBe(expectsAnd ? 'false' : 'true')
  expect(buttons[0]!.classList.contains('active')).toBe(expectsAnd)
  expect(buttons[1]!.classList.contains('active')).toBe(!expectsAnd)

  expect(ownConnectors(sheet)).toEqual(options.connectors)
}

describe('ScreeningRuleEditor 规则语义', () => {
  it('初始 AND：根组用“同时满足全部条件”，条件间是“并且”，按钮/aria 与节点一致', () => {
    const node: ScreeningRuleNode = {
      id: 'root',
      logic: 'AND',
      rules: [
        { id: 'a', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'b', field: 'roe', op: '>', value: 10 },
      ],
    }
    const wrapper = mountEditor(node)

    // 编辑的就是父组件持有的同一个节点对象（保存/运行稍后读取的也是它）。
    expect(wrapper.props('node')).toBe(node)
    expectLogicUi(wrapper.element, ROOT_COPY.AND, {
      isRoot: true,
      logic: 'AND',
      connectors: ['并且'],
    })
    expect(wrapper.findAll('.condition-line')).toHaveLength(2)
  })

  it('点击“任一成立”再点“全部成立”：真实节点 AND→OR→AND，按钮/文案/连接词同步且条件值不变', async () => {
    const node: ScreeningRuleNode = {
      id: 'root',
      logic: 'AND',
      rules: [
        { id: 'a', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'b', field: 'roe', op: '>', value: 10 },
      ],
    }
    const ruleRefs = [...node.rules]
    const rulesSnapshot = JSON.parse(JSON.stringify(node.rules)) as ScreeningRuleNode['rules']
    const wrapper = mountEditor(node)

    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且'] })

    await clickLogic(wrapper, 1)

    expect(node.logic, '点击“任一成立”必须改写父组件持有的同一个节点').toBe('OR')
    expect(wrapper.props('node')).toBe(node)
    expectLogicUi(wrapper.element, ROOT_COPY.OR, { isRoot: true, logic: 'OR', connectors: ['或者'] })
    // 只切 logic：条件对象引用、字段/关系/值、id 与嵌套结构都不许被顺手改写或 clone。
    expect(node.rules).toEqual(rulesSnapshot)
    expect(node.rules[0]).toBe(ruleRefs[0])
    expect(node.rules[1]).toBe(ruleRefs[1])
    expect(JSON.parse(JSON.stringify(node))).toEqual({ id: 'root', logic: 'OR', rules: rulesSnapshot })

    await clickLogic(wrapper, 0)

    expect(node.logic, '点击“全部成立”必须把同一个节点改回 AND').toBe('AND')
    expect(wrapper.props('node')).toBe(node)
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且'] })
    expect(node.rules).toEqual(rulesSnapshot)
    expect(node.rules[0]).toBe(ruleRefs[0])
    expect(node.rules[1]).toBe(ruleRefs[1])
    // 业务约束/条件行数量不因切换逻辑而变：仍是 2 条、上限 20、条件行 2 行。
    expect(wrapper.findAll('.condition-line')).toHaveLength(2)
    expect(wrapper.find('.rule-actions > span').text()).toBe('2 / 20 条')
  })

  it('切换到区间时清除旧字段比较，保持后端规则合法', async () => {
    const node: ScreeningRuleNode = {
      id: 'root',
      logic: 'AND',
      rules: [{ id: 'a', field: 'pe_ttm', op: '<', value: 15, right_field: 'roe' }],
    }
    const wrapper = mountEditor(node)
    const row = wrapper.findComponent({ name: 'RuleConditionRow' })

    await row.vm.$emit('update:op', 'between')

    const condition = node.rules[0]
    expect('right_field' in condition && condition.right_field).toBeUndefined()
  })

  it('嵌套组：组内 OR 显示“组内任一条件成立/或者”，切回 AND 用组内文案，根组语义与节点不变', async () => {
    const nested: ScreeningRuleNode = {
      id: 'nested',
      logic: 'OR',
      rules: [
        { id: 'n1', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'n2', field: 'roe', op: '>', value: 10 },
      ],
    }
    const node: ScreeningRuleNode = {
      id: 'root',
      logic: 'AND',
      rules: [
        { id: 'a', field: 'pe_ttm', op: '<', value: 15 },
        nested,
      ],
    }
    const nestedRulesSnapshot = JSON.parse(JSON.stringify(nested.rules)) as ScreeningRuleNode['rules']
    const wrapper = mountEditor(node)
    const nestedSheet = nestedScope(wrapper)

    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且'] })
    // 同一张 OR 逻辑：根组是“满足任意一个条件”，组内必须是“组内任一条件成立”。
    expectLogicUi(nestedSheet.element, NESTED_COPY.OR, { isRoot: false, logic: 'OR', connectors: ['或者'] })
    expect(wrapper.props('node')).toBe(node)
    expect(node.rules[1]).toBe(nested)

    await clickLogic(nestedSheet, 0)

    expect(nested.logic).toBe('AND')
    expect(node.logic).toBe('AND')
    expect(node.rules[1]).toBe(nested)
    expect(nested.rules).toEqual(nestedRulesSnapshot)
    expect(wrapper.props('node')).toBe(node)
    expectLogicUi(nestedSheet.element, NESTED_COPY.AND, { isRoot: false, logic: 'AND', connectors: ['并且'] })
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且'] })
    expect(nestedSheet.text()).not.toContain('组内任一条件成立')
    expect(nestedSheet.text()).not.toContain('或者')
    expect(wrapper.text()).not.toContain('满足任意一个条件')
  })

  it('同一 OR 逻辑：根组显示“满足任意一个条件”，组内显示“组内任一条件成立”，反向切 AND 互不影响节点', async () => {
    const nested: ScreeningRuleNode = {
      id: 'nested-or',
      logic: 'OR',
      rules: [
        { id: 'n1', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'n2', field: 'roe', op: '>', value: 10 },
      ],
    }
    const node: ScreeningRuleNode = {
      id: 'root-or',
      logic: 'OR',
      rules: [
        { id: 'a', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'b', field: 'roe', op: '>', value: 10 },
        nested,
      ],
    }
    const nestedRulesSnapshot = JSON.parse(JSON.stringify(nested.rules)) as ScreeningRuleNode['rules']
    const wrapper = mountEditor(node)
    const nestedSheet = nestedScope(wrapper)

    // 同一张 OR 逻辑同时出现在根组和组内：标题按 isRoot 区分，连接词都应是“或者”。
    expectLogicUi(wrapper.element, ROOT_COPY.OR, { isRoot: true, logic: 'OR', connectors: ['或者', '或者'] })
    expectLogicUi(nestedSheet.element, NESTED_COPY.OR, { isRoot: false, logic: 'OR', connectors: ['或者'] })
    expect(wrapper.props('node')).toBe(node)
    const rootHeader = childWithClass(wrapper.element, 'logic-statement')
    const nestedHeader = childWithClass(nestedSheet.element, 'logic-statement')
    expect(rootHeader?.textContent).toContain('满足任意一个条件')
    expect(rootHeader?.textContent).not.toContain('组内任一条件成立')
    expect(nestedHeader?.textContent).toContain('组内任一条件成立')
    expect(nestedHeader?.textContent).not.toContain('满足任意一个条件')

    // 反向：根组 OR → AND（不是只验 AND → OR）；只改根组节点，组内保持 OR。
    await clickLogic(wrapper, 0)

    expect(node.logic).toBe('AND')
    expect(nested.logic).toBe('OR')
    expect(node.rules[2]).toBe(nested)
    expect(wrapper.props('node')).toBe(node)
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且', '并且'] })
    expectLogicUi(nestedSheet.element, NESTED_COPY.OR, { isRoot: false, logic: 'OR', connectors: ['或者'] })

    // 再切组内 OR → AND：只改组内节点，根组保持 AND。
    await clickLogic(nestedSheet, 0)

    expect(node.logic).toBe('AND')
    expect(nested.logic).toBe('AND')
    expect(node.rules[2]).toBe(nested)
    expect(wrapper.props('node')).toBe(node)
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且', '并且'] })
    expectLogicUi(nestedSheet.element, NESTED_COPY.AND, { isRoot: false, logic: 'AND', connectors: ['并且'] })
    expect(nested.rules).toEqual(nestedRulesSnapshot)
  })

  it('reactive 节点（ScreeningPage 实际传入形态）：点击与外部原地改写 logic 都同步投影', async () => {
    const node = reactive<ScreeningRuleNode>({
      id: 'root-reactive',
      logic: 'AND',
      rules: [
        { id: 'a', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'b', field: 'roe', op: '>', value: 10 },
      ],
    })
    const wrapper = mountEditor(node)

    await clickLogic(wrapper, 1)

    expect(wrapper.props('node')).toBe(node)
    expect(node.logic).toBe('OR')
    expectLogicUi(wrapper.element, ROOT_COPY.OR, { isRoot: true, logic: 'OR', connectors: ['或者'] })

    // 模拟 applyLoadedRule / 草稿载入：父组件原地改 reactive 节点的 logic（不换对象引用）。
    node.logic = 'AND'
    await nextTick()
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且'] })
  })

  it('props.node 替换后投影跟随新对象：不残留旧逻辑，后续点击只改新节点', async () => {
    const oldNode: ScreeningRuleNode = {
      id: 'old-root',
      logic: 'AND',
      rules: [
        { id: 'a', field: 'pe_ttm', op: '<', value: 15 },
        { id: 'b', field: 'roe', op: '>', value: 10 },
      ],
    }
    const wrapper = mountEditor(oldNode)
    await clickLogic(wrapper, 1)
    expect(oldNode.logic).toBe('OR')
    expectLogicUi(wrapper.element, ROOT_COPY.OR, { isRoot: true, logic: 'OR', connectors: ['或者'] })

    const newNode: ScreeningRuleNode = {
      id: 'new-root',
      logic: 'AND',
      rules: [
        { id: 'c', field: 'pe_ttm', op: '<', value: 12 },
        { id: 'd', field: 'roe', op: '>', value: 8 },
      ],
    }
    // 父组件换成新对象：不能还拿着旧对象的 OR 投影/旧 toRef。
    await wrapper.setProps({ node: newNode })
    expect(wrapper.props('node')).toBe(newNode)
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: ['并且'] })

    // 让旧对象当前状态与新对象刻意不同，证明后续点击只写当前节点。
    oldNode.logic = 'AND'
    await clickLogic(wrapper, 1)
    expect(newNode.logic).toBe('OR')
    expect(oldNode.logic).toBe('AND')
    expect(wrapper.props('node')).toBe(newNode)
    expectLogicUi(wrapper.element, ROOT_COPY.OR, { isRoot: true, logic: 'OR', connectors: ['或者'] })

    // 再换一个 AND 空节点：从 OR 投影切回 AND，且空状态 old 节点不被碰。
    const thirdNode: ScreeningRuleNode = { id: 'third-root', logic: 'AND', rules: [] }
    await wrapper.setProps({ node: thirdNode })
    expect(wrapper.props('node')).toBe(thirdNode)
    expectLogicUi(wrapper.element, ROOT_COPY.AND, { isRoot: true, logic: 'AND', connectors: [] })
    expect(wrapper.text()).toContain('尚未设置条件')
    expect(oldNode.logic).toBe('AND')
    expect(newNode.logic).toBe('OR')
    expect(thirdNode.logic).toBe('AND')
  })
})
