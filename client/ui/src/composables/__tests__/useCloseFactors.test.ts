import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { expect, it, vi } from 'vitest'
import { useCloseFactors } from '../useCloseFactors'

it('收盘快照回读只在可见页面激活，卸载后移除窗口监听', async () => {
  const shown = ref(true)
  const read = vi.fn().mockResolvedValue({ code: 200, data: '已归档' })
  const Panel = defineComponent({ setup() {
    const { data } = useCloseFactors<string>(read)
    return () => h('p', data.value)
  } })
  const page = mount(defineComponent({ setup: () => () => h(KeepAlive, null, () => shown.value ? h(Panel) : null) }))
  await flushPromises()

  expect(page.text()).toBe('已归档')
  expect(read).toHaveBeenCalledTimes(1)
  shown.value = false
  await nextTick()
  window.dispatchEvent(new Event('focus'))
  await flushPromises()
  expect(read).toHaveBeenCalledTimes(1)
  shown.value = true
  await flushPromises()
  expect(read).toHaveBeenCalledTimes(2)
  page.unmount()
  window.dispatchEvent(new Event('focus'))
  await flushPromises()
  expect(read).toHaveBeenCalledTimes(2)
})
