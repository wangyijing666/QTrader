<script setup lang="ts">
import type { Component } from 'vue'
import { useRouter, useRoute } from 'vue-router'
defineProps<{ aiOpen?: boolean }>()
import IconPortfolio from '@/components/icons/IconPortfolio.vue'
import IconChart from '@/components/icons/IconChart.vue'
import IconMetrics from '@/components/icons/IconMetrics.vue'
import IconPattern from '@/components/icons/IconPattern.vue'
import IconStrategy from '@/components/icons/IconStrategy.vue'
import IconPlans from '@/components/icons/IconPlans.vue'
import IconSunrise from '@/components/icons/IconSunrise.vue'
import IconReview from '@/components/icons/IconReview.vue'
import IconSettings from '@/components/icons/IconSettings.vue'
import IconDataCenter from '@/components/icons/IconDataCenter.vue'
import IconTraining from '@/components/icons/IconTraining.vue'
import IconSim from '@/components/icons/IconSim.vue'
import IconLogs from '@/components/icons/IconLogs.vue'
import IconKnowledge from '@/components/icons/IconKnowledge.vue'
import IconMemory from '@/components/icons/IconMemory.vue'

const router = useRouter()
const route = useRoute()

type MenuItem = {
  key: string
  label: string
} & ({ icon: Component; href?: never } | { href: string; icon?: never })

interface MenuSection {
  key: string
  label?: string
  items: MenuItem[]
}

const grafanaUrl = import.meta.env.VITE_QTRADER_GRAFANA_URL?.trim() || 'http://127.0.0.1:3000/'

const menuItems: MenuItem[] = [
  { key: 'holdings', label: '持仓', icon: IconPortfolio },
  { key: 'market', label: '行情', icon: IconChart },
  { key: 'sector-rotation', label: '板块轮动', icon: IconMetrics },
  { key: 'impact-factors', label: '影响因子', icon: IconMetrics },
  { key: 'patterns', label: '形态雷达', icon: IconPattern },
  { key: 'strategy', label: '策略', icon: IconStrategy },
  { key: 'training', label: 'AI训练营', icon: IconTraining },
  { key: 'sim', label: '模拟盘', icon: IconSim },
  { key: 'plans', label: '交易计划', icon: IconPlans },
  { key: 'brief', label: '盘前晨报', icon: IconSunrise },
  { key: 'review', label: '盘后复盘', icon: IconReview },
  // spec 89：研报知识库（RAG 检索 + 引用溯源）。放在「复盘」之后、「数据中心」之前。
  { key: 'knowledge', label: '知识库', icon: IconKnowledge },
  // spec 43：Agent 记忆（用户自己的结论）。放在「知识库」之后 ——
  // 与外部研报知识库相邻，语义上是一组。
  { key: 'memory', label: '记忆库', icon: IconMemory },
  { key: 'data-center', label: '数据中心', icon: IconDataCenter },
  { key: 'logs', label: '日志', icon: IconLogs },
]

const menuSections: MenuSection[] = [
  { key: 'main', items: menuItems },
  {
    key: 'observability',
    label: '观测',
    items: [
      { key: 'runtime-monitoring', label: '运行监控', href: grafanaUrl },
      // 指标看板沿用 /observability，Flask 的 /metrics 用于指标抓取。
      { key: 'observability', label: '指标看板', icon: IconMetrics },
    ],
  },
  { key: 'settings', items: [{ key: 'settings', label: '设置', icon: IconSettings }] },
]

function isActive(key: string): boolean {
  if (key === 'holdings') {
    return route.name === 'holdings' || route.name === 'stock-detail'
  }
  return route.name === key
}

function navigate(key: string) {
  if (key === 'holdings') {
    router.push('/')
  } else if (key === 'impact-factors') {
    router.push({ name: 'impact-factors', query: { view: 'selection' } })
  } else {
    router.push(`/${key}`)
  }
}
</script>

<template>
  <div class="sidebar">
    <div class="sidebar-logo">
      <div class="logo-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="var(--color-primary)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="22 12 18 12 15 21 9 3 6 12 2 12" />
        </svg>
      </div>
      <div class="logo-text">
        <span class="logo-title">QTrader</span>
        <span class="logo-sub">quantitative trading</span>
      </div>
    </div>

    <!-- AI 开关按钮 -->
    <button type="button" class="ai-btn" title="AI 助手" aria-label="AI 助手" :aria-expanded="!!aiOpen" aria-controls="qtrader-chat" @click="$emit('toggle-ai')">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
        <line x1="9" y1="10" x2="15" y2="10" />
      </svg>
      AI 助手
    </button>

    <nav class="sidebar-menu" aria-label="主导航">
      <div
        v-for="section in menuSections"
        :key="section.key"
        class="menu-section"
        :role="section.label ? 'group' : undefined"
        :aria-label="section.label"
      >
        <span v-if="section.label" class="menu-section-title" aria-hidden="true">{{ section.label }}</span>
        <template v-for="item in section.items" :key="item.key">
          <a
            v-if="item.href"
            class="menu-item"
            :href="item.href"
            target="_blank"
            rel="noopener noreferrer"
            :aria-label="`${item.label}（在新标签页打开 Grafana）`"
            title="在新标签页打开 Grafana"
          >
            <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="4" width="18" height="13" rx="2" />
              <path d="M8 21h8m-4-4v4M6 11h3l2-3 2 6 2-3h3" />
            </svg>
            <span class="menu-label">{{ item.label }}</span>
            <svg class="menu-external-icon" aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
              <path d="M4 12l8-8M6 4h6v6" />
            </svg>
          </a>
          <button
            v-else
            type="button"
            class="menu-item"
            :class="{ active: isActive(item.key) }"
            :aria-current="isActive(item.key) ? 'page' : undefined"
            :aria-label="item.label"
            :title="item.label"
            @click="navigate(item.key)"
          >
            <component :is="item.icon" :size="20" />
            <span class="menu-label">{{ item.label }}</span>
          </button>
        </template>
      </div>
    </nav>

    <div class="sidebar-footer">v0.1.0</div>
  </div>
</template>

<style scoped>
.sidebar {
  padding-bottom: 32px;
  width: var(--sidebar-width);
  background: var(--color-sidebar);
  color: var(--color-sidebar-text);
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  border-right: 1px solid rgba(255,255,255,0.04);
  user-select: none;
}

/* ── Logo ── */
.sidebar-logo {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 18px 18px 16px;
  border-bottom: 1px solid rgba(255,255,255,0.06);
}
.logo-icon {
  width: 32px;
  height: 32px;
  background: var(--color-primary-bg);
  border-radius: var(--radius-md);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.logo-icon svg {
  width: 18px;
  height: 18px;
}
.logo-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.logo-title {
  font-size: 15px;
  font-weight: 700;
  color: #fff;
  letter-spacing: 0.3px;
}
.logo-sub {
  font-size: 10px;
  color: rgba(255,255,255,0.68);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* ── AI 按钮 ── */
.ai-btn {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 10px 12px;
  padding: 8px 12px;
  border: 1px solid rgba(26, 115, 232, 0.25);
  border-radius: var(--radius-md);
  background: var(--color-primary-bg);
  color: #86c2ff;
  font-size: var(--text-sm);
  font-family: inherit;
  cursor: pointer;
  transition: var(--transition-base);
}
.ai-btn:hover {
  background: rgba(26, 115, 232, 0.2);
  border-color: rgba(26, 115, 232, 0.4);
}
.ai-btn svg {
  width: 16px;
  height: 16px;
  flex-shrink: 0;
}

/* ── 菜单 ── */
.sidebar-menu {
  flex: 1;
  padding: 4px 8px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.menu-section {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  gap: 2px;
}
.menu-section-title {
  padding: 8px 12px 2px;
  font-size: var(--text-xs);
  font-weight: 600;
}
.menu-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  cursor: pointer;
  font-size: var(--text-sm);
  color: var(--color-sidebar-text);
  transition: var(--transition-fast);
  position: relative;
  /* button 复位：保持与原 div 完全一致的外观（P2-5 改为 button 以获得键盘可达性） */
  width: 100%;
  border: none;
  background: transparent;
  font-family: inherit;
  text-align: left;
  text-decoration: none;
}
.menu-item:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: -2px;
}
.menu-item:hover {
  color: var(--color-sidebar-text-hover);
  background: var(--color-sidebar-hover);
}
.menu-item.active {
  color: var(--color-sidebar-text-active);
  background: var(--color-sidebar-active);
}
.menu-item.active::before {
  content: '';
  position: absolute;
  left: -8px;
  top: 50%;
  transform: translateY(-50%);
  width: 3px;
  height: 20px;
  background: var(--color-sidebar-indicator);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
}
.menu-item svg {
  flex-shrink: 0;
  opacity: 0.7;
}
.menu-item:hover svg,
.menu-item.active svg {
  opacity: 1;
}
.menu-external-icon {
  margin-inline-start: auto;
}
.menu-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ── Footer ── */
.sidebar-footer {
  padding: 12px 18px;
  border-top: 1px solid rgba(255,255,255,0.06);
  font-size: 11px;
  color: rgba(255,255,255,0.62);
}
@media (max-width: 900px) {
  .sidebar {
    width: var(--sidebar-collapsed);
  }
  .sidebar-logo {
    justify-content: center;
    padding-inline: 12px;
  }
  .logo-text,
  .menu-section-title,
  .menu-external-icon,
  .sidebar-footer {
    display: none;
  }
  .ai-btn,
  .menu-item {
    justify-content: center;
    padding-inline: 0;
  }
  .sidebar-menu { padding-inline: 3px; }
  .menu-item { flex-direction: column; gap: 3px; padding-block: 7px; }
  .menu-label { font-size: var(--text-xs); max-width: 100%; }
  .menu-item.active::before { left: -3px; }
  .ai-btn {
    margin-inline: 10px;
    font-size: 0;
  }
}
</style>
