<script setup lang="ts">
/**
 * 数据补充提醒弹窗（46-SPEC）— 全局挂载于 AppLayout，重启后首次打开可见
 *
 * 展示：应采集日 + 缺口清单（任务名 / 缺失交易日 / 建议动作）
 * 每项缺口直达数据中心对应分类；「稍后处理」本会话不再弹。
 * 本弹窗只告知，不自动补采。
 */
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { datasets } from '@/components/data-center/catalog'
import { useGapAlertStore } from '@/stores/gapAlert'
import Modal from '@/components/common/Modal.vue'

const store = useGapAlertStore()
const router = useRouter()

const gaps = computed(() => store.report?.gaps || [])
const expected = computed(() => store.report?.expected_date || '')
const actions = computed(() => {
  const keys = new Set(gaps.value.map(gap => gap.kind === 'kline' ? 'tdx_import' : gap.task_key))
  const matching = datasets.filter(item => keys.has(item.key)).map(item => ({
    key: item.key,
    label: `去数据中心补${item.key === 'tdx_import' ? '日线' : item.label}`,
    path: item.key === 'tdx_import' ? '/data-center' : `/data-center?dataset=${item.key}`,
  }))
  return matching.length < keys.size
    ? [...matching, { key: 'overview', label: '去数据中心查询', path: '/data-center?dataset=overview' }]
    : matching
})

function later() {
  store.dismiss()
}

function goTo(path: string): void {
  store.dismiss()
  router.push(path)
}
</script>

<template>
  <Modal :show="store.visible" @update:show="later" title="数据补充提醒">
    <div v-if="store.visible" class="gap-alert">
      <div class="gap-intro">
        检测到 <b>{{ gaps.length }}</b> 项采集数据在软件关闭期间漏采（应采集至
        <b>{{ expected }}</b>）。请按下方提示手动补充。
      </div>
      <ul class="gap-list">
        <li v-for="g in gaps" :key="g.task_key" class="gap-item">
          <div class="gap-item-hd">
            <span class="gap-task">{{ g.task_name }}</span>
            <span class="gap-task-key">{{ g.task_key }}</span>
          </div>
          <div class="gap-days">{{ g.message }}</div>
          <div class="gap-suggest">{{ g.suggest }}</div>
        </li>
      </ul>
      <div class="gap-actions">
        <button v-for="(action, index) in actions" :key="action.key" class="gap-btn"
                :class="index === 0 ? 'primary' : 'secondary'" @click="goTo(action.path)">{{ action.label }}</button>
        <button class="gap-btn secondary" @click="later">稍后处理</button>
      </div>
    </div>
  </Modal>
</template>

<style scoped>
.gap-alert {
  font-size: 13px;
  color: var(--color-text-secondary);
  line-height: 1.6;
}
.gap-intro {
  margin-bottom: 12px;
}
.gap-intro b {
  color: var(--color-text);
}
.gap-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 320px;
  overflow-y: auto;
}
.gap-item {
  background: var(--color-surface-alt);
  border-radius: var(--radius-md);
  padding: 8px 10px;
  margin-bottom: 8px;
}
.gap-item-hd {
  display: flex;
  align-items: center;
  gap: 8px;
}
.gap-task {
  font-weight: 600;
  color: var(--color-text);
}
.gap-task-key {
  font-size: 11px;
  color: var(--color-text-muted);
}
.gap-days {
  margin-top: 2px;
}
.gap-suggest {
  margin-top: 2px;
  font-size: 12px;
  color: var(--color-text-muted);
}
.gap-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}
.gap-btn {
  padding: 7px 18px;
  border: none;
  border-radius: var(--radius-md);
  font-size: 13px;
  cursor: pointer;
}
.gap-btn.primary {
  background: var(--color-primary);
  color: #fff;
}
.gap-btn.primary:hover {
  background: var(--color-primary-hover);
}
.gap-btn.secondary {
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  border: 1px solid var(--color-border);
}
.gap-btn.secondary:hover {
  background: var(--color-border);
  color: var(--color-text);
}
</style>
