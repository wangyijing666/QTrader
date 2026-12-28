import { ref } from 'vue'
import { useOperationStore } from '@/stores/operation'
import type { ApiResponse } from '@/types'

/** 接口错误必须和一次成功的空查询分开处理。 */
export function sectionData<T>(r: ApiResponse<T>): T {
  if (r.code !== 200) throw new Error(r.message || r.msg || r.error || '行情读取失败')
  return r.data
}

/** 卡片按钮和页面调度共享在途请求。附属数据出错时保留主内容，并把原因上报操作栏。 */
export function useMarketSection(title: string, request: (force: boolean) => Promise<string | void>) {
  const operations = useOperationStore()
  const loading = ref(false)
  const loadError = ref('')
  let pending: Promise<string> | null = null

  function load(force = false): Promise<string> {
    if (pending) return pending
    loading.value = true
    loadError.value = ''
    pending = request(force).then(warning => warning || '').catch((error: unknown) => {
      loadError.value = error instanceof Error ? error.message : String(error)
      return loadError.value
    }).finally(() => {
      loading.value = false
      pending = null
    })
    return pending
  }

  async function refresh() {
    if (pending) return
    const id = operations.start(`刷新${title}`, 'ui', 'market', title)
    const error = await load(true)
    if (error) operations.fail(id, error)
    else operations.complete(id)
  }

  return { loading, loadError, load, refresh }
}
