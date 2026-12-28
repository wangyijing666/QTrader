<script setup lang="ts">
/**
 * QMT 数据源全局提示条（Spec 104、111）
 *
 * 背景（实测）：QMT 终端未启动时，行情页要转 35 秒、模拟盘 54 秒才返回 **HTTP 200**，
 * 前端拿到的是空数据——用户看到的是「页面卡了」，而不是「数据源没连上」。
 * 本组件把「未连接」这件事显式说出来，并告诉用户该怎么办。
 *
 * 设计约束：
 *  - **不阻断**页面渲染与轮询：只是一条横幅，不遮罩、不禁用交互；
 *  - **不发重请求**：`/api/health` 现在是纯状态读取（不发 IO），30s 轮询成本可忽略；
 *  - 后端不可达时**不显示**本横幅 —— 那不是「数据源问题」，由其它渠道（告警/状态栏）承担，
 *    避免把「服务挂了」误报成「QMT 没启动」。
 */
import { onMounted, onUnmounted, ref } from 'vue'
import { getHealth } from '@/api/system'

const POLL_MS = 60000

const degraded = ref(false)
const disabled = ref(false)
const reason = ref('')
let timer: ReturnType<typeof setInterval> | null = null

async function load(): Promise<void> {
  if (document.visibilityState === 'hidden') return
  try {
    const health = await getHealth()
    const ds = health?.data_source
    degraded.value = ds?.degraded === true
    disabled.value = ds?.disabled === true
    reason.value = ds?.reason || ''
  } catch {
    degraded.value = false
    disabled.value = false
    reason.value = ''
  }
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'visible') void load()
}

onMounted(() => {
  void load()
  timer = setInterval(load, POLL_MS)
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onUnmounted(() => {
  if (timer) clearInterval(timer)
  timer = null
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div v-if="degraded" class="data-source-banner" role="status">
    <span class="banner-icon" aria-hidden="true">!</span>
    <span class="banner-text">
      {{ disabled ? 'QMT 已手动停用。' : 'QMT 未连接。' }}
      账户、持仓与实时行业排行暂不可用。公开行情请查看各页面标注的来源和时间。
    </span>
    <span v-if="reason && !disabled" class="banner-reason">{{ reason }}</span>
  </div>
</template>

<style scoped>
.data-source-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 14px;
  margin: 0 0 1px;
  background: rgba(234, 179, 8, 0.14);
  border-bottom: 1px solid rgba(234, 179, 8, 0.35);
  color: #6b4e00;
  font-size: var(--text-sm);
  line-height: 1.5;
}
.banner-icon {
  flex-shrink: 0;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: #b45309;
  color: #fff;
  font-weight: 700;
  font-size: 11px;
  display: flex;
  align-items: center;
  justify-content: center;
}
.banner-text {
  flex: 1 1 auto;
  min-width: 0;
}
.banner-reason {
  flex-shrink: 0;
  opacity: 0.75;
  font-size: 12px;
}
</style>
