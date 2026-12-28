import { onActivated, onDeactivated, onMounted, onUnmounted, ref, shallowRef, watchEffect } from 'vue'
import { isAxiosError } from 'axios'
import type { ApiResponse } from '@/types'

/** 页面激活或重新获得焦点时回读收盘快照，已过期的请求不能覆盖新证券。 */
export function useCloseFactors<T>(read: () => Promise<ApiResponse<T>> | undefined) {
  const data = shallowRef<T>()
  const loading = ref(false)
  const error = ref('')
  const revision = ref(0)
  const active = ref(true)
  function refresh() { revision.value++ }
  onMounted(() => window.addEventListener('focus', refresh))
  onUnmounted(() => window.removeEventListener('focus', refresh))
  onDeactivated(() => { active.value = false })
  onActivated(() => { active.value = true })
  watchEffect(async (onCleanup) => {
    void revision.value
    if (!active.value) return
    let current = true
    onCleanup(() => { current = false })
    data.value = undefined
    error.value = ''
    loading.value = false
    try {
      const request = read()
      if (!request) return
      loading.value = true
      const response = await request
      if (!current) return
      if (response.code !== 200 || !response.data) throw new Error(response.msg || '收盘因子读取失败')
      data.value = response.data
    } catch (cause) {
      if (current) error.value = isAxiosError<{ msg?: string }>(cause) && cause.response?.data?.msg
        ? cause.response.data.msg : cause instanceof Error ? cause.message : '收盘因子读取失败'
    } finally {
      if (current) loading.value = false
    }
  })
  return { data, loading, error, refresh }
}
