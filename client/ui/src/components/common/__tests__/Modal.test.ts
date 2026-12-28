/**
 * Modal 无障碍测试（P2-5）
 *
 * 覆盖：role="dialog" + aria-modal + aria-label、关闭按钮 aria-label、
 * Esc 关闭、打开时聚焦弹窗容器、关闭/卸载后清理全局监听。
 */
import { describe, it, expect, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import Modal from '../Modal.vue'

function mountModal(show = false, title = '板块详情') {
  return mount(Modal, {
    props: { show, title },
    slots: { default: '<div class="body-content">内容</div>' },
    attachTo: document.body,
  })
}

function pressEscape() {
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
}

describe('Modal 无障碍', () => {
  afterEach(() => {
    document.body.style.overflow = ''
  })

  it('未打开时不渲染任何内容', () => {
    const wrapper = mountModal(false)
    expect(document.querySelector('.modal-overlay')).toBeNull()
    wrapper.unmount()
  })

  it('打开后渲染 role="dialog" + aria-modal + aria-label', async () => {
    const wrapper = mountModal(false)
    await wrapper.setProps({ show: true })
    await nextTick()

    const box = document.querySelector('.modal-box')!
    expect(box).not.toBeNull()
    expect(box.getAttribute('role')).toBe('dialog')
    expect(box.getAttribute('aria-modal')).toBe('true')
    expect(box.getAttribute('aria-label')).toBe('板块详情')
    expect(box.getAttribute('tabindex')).toBe('-1')
    wrapper.unmount()
  })

  it('无 title 时 aria-label 回退为「对话框」', async () => {
    const wrapper = mount(Modal, { props: { show: true }, attachTo: document.body })
    await nextTick()
    expect(document.querySelector('.modal-box')!.getAttribute('aria-label')).toBe('对话框')
    wrapper.unmount()
  })

  it('标题插槽内容仍渲染在 hd-title 中', async () => {
    const wrapper = mount(Modal, {
      props: { show: true },
      slots: { header: '<span class="custom-hd">自定义标题</span>', default: '<p>正文</p>' },
      attachTo: document.body,
    })
    await nextTick()
    expect(document.querySelector('.custom-hd')!.textContent).toBe('自定义标题')
    wrapper.unmount()
  })

  it('关闭按钮带 aria-label 且点击后 emit update:show=false', async () => {
    const wrapper = mountModal(true)
    await nextTick()
    const closeBtn = document.querySelector('.hd-close') as HTMLButtonElement
    expect(closeBtn.getAttribute('aria-label')).toBe('关闭弹窗')
    closeBtn.click()
    await nextTick()
    expect(wrapper.emitted('update:show')).toEqual([[false]])
    wrapper.unmount()
  })

  it('Esc 关闭弹窗（emit update:show=false）', async () => {
    const wrapper = mountModal(true)
    await nextTick()
    pressEscape()
    expect(wrapper.emitted('update:show')).toEqual([[false]])
    wrapper.unmount()
  })

  it('未打开时 Esc 不产生事件', async () => {
    const wrapper = mountModal(false)
    pressEscape()
    expect(wrapper.emitted('update:show')).toBeUndefined()
    wrapper.unmount()
  })

  it('关闭后解除 Esc 监听（再按 Esc 不再 emit）', async () => {
    const wrapper = mountModal(true)
    await nextTick()
    await wrapper.setProps({ show: false })
    await nextTick()
    pressEscape()
    expect(wrapper.emitted('update:show')).toBeUndefined()
    wrapper.unmount()
  })

  it('卸载后解除 Esc 监听（不留全局副作用）', async () => {
    const wrapper = mountModal(true)
    await nextTick()
    wrapper.unmount()
    expect(() => pressEscape()).not.toThrow()
    expect(document.body.style.overflow).toBe('')
  })

  it('打开时聚焦弹窗容器（键盘焦点不留在背后页面）', async () => {
    const wrapper = mountModal(false)
    await wrapper.setProps({ show: true })
    await nextTick()
    await nextTick()
    expect(document.activeElement).toBe(document.querySelector('.modal-box'))
    wrapper.unmount()
  })

  it('打开时锁定 body 滚动，关闭后恢复', async () => {
    const wrapper = mountModal(false)
    await wrapper.setProps({ show: true })
    await nextTick()
    expect(document.body.style.overflow).toBe('hidden')
    await wrapper.setProps({ show: false })
    await nextTick()
    expect(document.body.style.overflow).toBe('')
    wrapper.unmount()
  })

  it('两个弹窗时仅顶层响应 Esc，关闭后焦点逐层返回并恢复原滚动设置', async () => {
    document.body.style.overflow = 'auto'
    const button = document.createElement('button')
    document.body.appendChild(button)
    button.focus()
    const first = mountModal(true, '计划提醒')
    const second = mountModal(false, '行情详情')
    try {
      await nextTick()
      const trigger = document.querySelector<HTMLButtonElement>('.hd-close')!
      trigger.focus()
      await second.setProps({ show: true })
      await nextTick()
      pressEscape()
      expect(second.emitted('update:show')).toEqual([[false]])
      expect(first.emitted('update:show')).toBeUndefined()
      await second.setProps({ show: false })
      expect(document.body.style.overflow).toBe('hidden')
      expect(document.activeElement).toBe(trigger)
      await first.setProps({ show: false })
      expect(document.activeElement).toBe(button)
      expect(document.body.style.overflow).toBe('auto')
    } finally {
      first.unmount()
      second.unmount()
      button.remove()
    }
  })

  it('卸载下层不会解锁或移动仍打开的顶层焦点', async () => {
    const first = mountModal(true, '行情详情')
    const second = mountModal(true, '提醒')
    await nextTick()
    first.unmount()
    try {
      expect(document.body.style.overflow).toBe('hidden')
      expect(document.activeElement?.getAttribute('aria-label')).toBe('提醒')
      pressEscape()
      expect(second.emitted('update:show')).toHaveLength(1)
    } finally {
      second.unmount()
    }
    expect(document.body.style.overflow).toBe('')
  })

  it('Tab 和 Shift+Tab 在当前弹窗内循环，输入法选词时不关闭', async () => {
    const wrapper = mount(Modal, {
      props: { show: true, title: '编辑' }, attachTo: document.body,
      slots: { default: '<button disabled>禁用</button><input aria-label="填写" />' },
    })
    try {
      await nextTick()
      const first = document.querySelector<HTMLButtonElement>('.hd-close')!
      const last = document.querySelector<HTMLInputElement>('input[aria-label="填写"]')!
      last.focus()
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', cancelable: true }))
      expect(document.activeElement).toBe(first)
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, cancelable: true }))
      expect(document.activeElement).toBe(last)
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', isComposing: true }))
      expect(wrapper.emitted('update:show')).toBeUndefined()
    } finally {
      wrapper.unmount()
    }
  })

  it('点击遮罩空白处关闭（@click.self）', async () => {
    const wrapper = mountModal(true)
    await nextTick()
    ;(document.querySelector('.modal-overlay') as HTMLElement).click()
    await nextTick()
    expect(wrapper.emitted('update:show')).toEqual([[false]])
    wrapper.unmount()
  })
})
