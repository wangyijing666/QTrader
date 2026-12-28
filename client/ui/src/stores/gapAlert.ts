/**
 * 数据补充告警 store（46-SPEC）
 *
 * 软件关闭期间错过的定时采集不会自动补跑：进程重启后首次打开界面时拉取
 * `/api/local/tasks/gaps` 自检报告，有缺口就弹窗告知用户到「数据中心」手动补充。
 *
 * - `init()` 幂等（AppLayout 启动时调用一次）
 * - `dismiss()` 写入 sessionStorage（键含 expected_date）：同一浏览器会话内刷新不重复弹；
 *   关闭浏览器重开 / 服务重启后应采集日变化 → 再次告知
 * - 拉取失败静默（不打扰用户，不影响主界面）
 */
import { ref, computed } from 'vue'
import { defineStore } from 'pinia'
import { getDataGaps } from '@/api/tasks'
import type { DataGapReport } from '@/types'

export const GAP_DISMISS_KEY = 'qtrader_gap_alert_dismissed'

/** 读取本会话已忽略的应采集日（不可用时回退空串） */
function readDismissed(): string {
  try {
    return sessionStorage.getItem(GAP_DISMISS_KEY) || ''
  } catch {
    return ''
  }
}

export const useGapAlertStore = defineStore('gapAlert', () => {
  const report = ref<DataGapReport | null>(null)
  const loading = ref(false)
  /** 本浏览器会话已关闭的应采集日（相同则不再弹） */
  const dismissedKey = ref<string>(readDismissed())
  let inited = false

  /** 启动时调用一次：拉取缺口自检报告（幂等） */
  async function init() {
    if (inited) return
    inited = true
    await check()
  }

  /** 重新拉取自检报告（用户补采后可手动刷新） */
  async function check() {
    loading.value = true
    try {
      const r = await getDataGaps()
      report.value = r?.data ?? null
    } catch {
      report.value = null     // 检测失败静默：不弹窗、不报错
    } finally {
      loading.value = false
    }
  }

  /** 是否真的存在待补充数据 */
  const hasGap = computed(() => !!report.value?.has_gap && (report.value?.gaps?.length || 0) > 0)

  /** 是否应展示弹窗（有缺口 + 本会话未忽略该应采集日） */
  const visible = computed(
    () => hasGap.value && !!report.value?.expected_date
      && dismissedKey.value !== report.value.expected_date,
  )

  /** 稍后处理：本会话不再弹（补齐后重开浏览器/次日仍会告知） */
  function dismiss() {
    const key = report.value?.expected_date || ''
    dismissedKey.value = key
    try {
      sessionStorage.setItem(GAP_DISMISS_KEY, key)
    } catch {
      /* 存储不可用降级为内存标记 */
    }
  }

  return { report, loading, dismissedKey, hasGap, visible, init, check, dismiss }
})
