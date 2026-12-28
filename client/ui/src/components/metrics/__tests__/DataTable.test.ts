import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import DataTable, { type DataColumn } from '../DataTable.vue'

const columns: DataColumn[] = [
  { key: 'name', label: '名称', width: '40%' },
  { key: 'value', label: '数值', align: 'right' },
]

function rows(count: number) {
  return Array.from({ length: count }, (_, index) => ({
    name: `row-${index + 1}`,
    value: index + 1,
  }))
}

describe('DataTable', () => {
  it('渲染列与当前页行', () => {
    const wrapper = mount(DataTable, {
      props: { columns, rows: rows(3), pageSize: 5 },
    })
    expect(wrapper.findAll('thead th').map(n => n.text())).toEqual(['名称', '数值'])
    expect(wrapper.findAll('tbody tr')).toHaveLength(3)
    expect(wrapper.text()).toContain('row-1')
    expect(wrapper.find('.table-footer').exists()).toBe(false)
    wrapper.unmount()
  })

  it('具名单元格保留对应列的表头和其他列的原始数值', () => {
    const wrapper = mount(DataTable, {
      props: { columns, rows: rows(1) },
      slots: { 'cell-name': ({ row }) => `中文名称（${row.name}）` },
    })
    expect(wrapper.get('thead th').attributes('scope')).toBe('col')
    expect(wrapper.findAll('tbody td').map(cell => cell.text())).toEqual(['中文名称（row-1）', '1'])
    wrapper.unmount()
  })

  it('超过 pageSize 时分页，翻页后显示剩余行', async () => {
    const wrapper = mount(DataTable, {
      props: { columns, rows: rows(7), pageSize: 5 },
    })
    expect(wrapper.findAll('tbody tr')).toHaveLength(5)
    expect(wrapper.find('.table-footer').text()).toContain('第 1 / 2 页')

    const buttons = wrapper.find('.table-footer').findAll('button')
    await buttons[1].trigger('click')
    expect(wrapper.findAll('tbody tr')).toHaveLength(2)
    expect(wrapper.text()).toContain('row-7')
    expect(wrapper.find('.table-footer').text()).toContain('第 2 / 2 页')
    wrapper.unmount()
  })

  it('rows 变化后回到第 1 页', async () => {
    const wrapper = mount(DataTable, {
      props: { columns, rows: rows(7), pageSize: 5 },
    })
    await wrapper.find('.table-footer').findAll('button')[1].trigger('click')
    expect(wrapper.findAll('tbody tr')).toHaveLength(2)

    await wrapper.setProps({ rows: rows(3) })
    expect(wrapper.findAll('tbody tr')).toHaveLength(3)
    expect(wrapper.find('.table-footer').exists()).toBe(false)
    wrapper.unmount()
  })

  it('空数据只显示空态，不渲染表格与分页条', () => {
    const wrapper = mount(DataTable, {
      props: { columns, rows: [], emptyText: '暂无数据' },
    })
    expect(wrapper.find('.table-empty').text()).toBe('暂无数据')
    expect(wrapper.find('table').exists()).toBe(false)
    expect(wrapper.find('.table-footer').exists()).toBe(false)
    wrapper.unmount()
  })

  it('可点击行抛出 row-click', async () => {
    const wrapper = mount(DataTable, {
      props: { columns, rows: rows(1), clickable: true },
    })
    await wrapper.find('tbody tr').trigger('click')
    expect(wrapper.emitted('row-click')?.[0]?.[0]).toMatchObject({ name: 'row-1' })
    wrapper.unmount()
  })
})
