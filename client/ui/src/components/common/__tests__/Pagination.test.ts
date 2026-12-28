/**
 * Pagination 组件测试（P2-5 抽取）
 *
 * 覆盖：首页 / 末页 / 省略号逻辑 / 点击 emit / 单页不渲染 / 边界不 emit
 * 以及「NewsList、ReportList 已改用共享组件」的重复消除守卫。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import Pagination from '../Pagination.vue'

function mountPager(props: { page: number; total: number; pageSize?: number }) {
  return mount(Pagination, {
    props,
    slots: { extra: '<span class="page-total">共 100 条</span>' },
  })
}

describe('Pagination 渲染', () => {
  it('总页数 ≤ 1 时整体不渲染（保持原 v-if="totalPages > 1" 行为）', () => {
    expect(mountPager({ page: 1, total: 10 }).find('.pagination').exists()).toBe(false)
    expect(mountPager({ page: 1, total: 0 }).find('.pagination').exists()).toBe(false)
    expect(mountPager({ page: 1, total: 11 }).find('.pagination').exists()).toBe(true)
  })

  it('页数 ≤ 7 时全部页码直出，无省略号', () => {
    const wrapper = mountPager({ page: 3, total: 70 })
    const nums = wrapper.findAll('.page-btn').map(b => b.text())
    expect(nums).toEqual(['上一页', '1', '2', '3', '4', '5', '6', '7', '下一页'])
    expect(wrapper.find('.page-ellipsis').exists()).toBe(false)
  })

  it('首页：上一页禁用，当前页高亮且带 aria-current', () => {
    const wrapper = mountPager({ page: 1, total: 100 })
    const btns = wrapper.findAll('.page-btn')
    expect(btns[0].text()).toBe('上一页')
    expect(btns[0].attributes('disabled')).toBeDefined()
    const active = wrapper.find('.page-btn.active')
    expect(active.text()).toBe('1')
    expect(active.attributes('aria-current')).toBe('page')
    // 非当前页无 aria-current（[1]=页码 1 为当前页，[2]=页码 2）
    expect(wrapper.findAll('.page-btn')[2].text()).toBe('2')
    expect(wrapper.findAll('.page-btn')[2].attributes('aria-current')).toBeUndefined()
  })

  it('末页：下一页禁用，最后一页高亮', () => {
    const wrapper = mountPager({ page: 10, total: 100 })
    const btns = wrapper.findAll('.page-btn')
    expect(btns[btns.length - 1].text()).toBe('下一页')
    expect(btns[btns.length - 1].attributes('disabled')).toBeDefined()
    expect(wrapper.find('.page-btn.active').text()).toBe('10')
  })

  it('中间页：首尾保留 + 两侧省略号', () => {
    const wrapper = mountPager({ page: 5, total: 100 })
    const labels = wrapper.findAll('.page-btn').map(b => b.text())
    // 上一页 [1] ... 3 4 5 6 7 ... 10 下一页
    expect(labels).toEqual(['上一页', '1', '3', '4', '5', '6', '7', '10', '下一页'])
    expect(wrapper.findAll('.page-ellipsis').map(e => e.text())).toEqual(['...', '...'])
  })

  it('靠近首页 / 末页时只出现一个省略号', () => {
    const near = mountPager({ page: 2, total: 100 })
    expect(near.findAll('.page-ellipsis').length).toBe(1)
    const nearEnd = mountPager({ page: 9, total: 100 })
    expect(nearEnd.findAll('.page-ellipsis').length).toBe(1)
  })

  it('渲染 extra 插槽内容（ReportList 的「共 N 条」）', () => {
    const wrapper = mountPager({ page: 1, total: 100 })
    expect(wrapper.find('.page-total').text()).toBe('共 100 条')
  })

  it('pageSize 参与总页数计算', () => {
    expect(mountPager({ page: 1, total: 25, pageSize: 10 }).findAll('.page-btn').length).toBe(5)
    expect(mountPager({ page: 1, total: 25, pageSize: 20 }).findAll('.page-btn').length).toBe(4)
  })
})

describe('Pagination 交互', () => {
  it('点击页码 emit change(目标页)', async () => {
    const wrapper = mountPager({ page: 3, total: 100 })
    await wrapper.findAll('.page-btn').find(b => b.text() === '4')!.trigger('click')
    expect(wrapper.emitted('change')).toEqual([[4]])
  })

  it('点击上一页 / 下一页 emit 相邻页', async () => {
    const wrapper = mountPager({ page: 3, total: 100 })
    await wrapper.find('.page-btn').trigger('click')  // 上一页
    const btns = wrapper.findAll('.page-btn')
    await btns[btns.length - 1].trigger('click')      // 下一页
    expect(wrapper.emitted('change')).toEqual([[2], [4]])
  })

  it('点击当前页不 emit（与原 goPage 行为一致）', async () => {
    const wrapper = mountPager({ page: 3, total: 100 })
    await wrapper.find('.page-btn.active').trigger('click')
    expect(wrapper.emitted('change')).toBeUndefined()
  })

  it('首页点击「上一页」/ 末页点击「下一页」不 emit（越界防护）', async () => {
    const first = mountPager({ page: 1, total: 100 })
    await first.find('.page-btn').trigger('click')
    expect(first.emitted('change')).toBeUndefined()

    const last = mountPager({ page: 10, total: 100 })
    const lastBtns = last.findAll('.page-btn')
    await lastBtns[lastBtns.length - 1].trigger('click')
    expect(last.emitted('change')).toBeUndefined()
  })
})

describe('分页重复实现已消除', () => {
  const here = dirname(fileURLToPath(import.meta.url))
  const dir = resolve(here, '..')
  const read = (f: string) => readFileSync(join(dir, f), 'utf-8')

  it.each(['NewsList.vue', 'ReportList.vue'])('%s 改用共享 Pagination 且不再自算页码', (file) => {
    const src = read(file)
    expect(src).toMatch(/import Pagination from '\.\/Pagination\.vue'/)
    expect(src).toContain('<Pagination')
    // 不再持有页数计算与 .page-btn 样式
    expect(src).not.toContain('totalPages')
    expect(src).not.toContain('.page-btn')
    expect(src).not.toContain('page-ellipsis')
  })
})
