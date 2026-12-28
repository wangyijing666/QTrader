<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import Sidebar from './Sidebar.vue'
import MainHeader from './MainHeader.vue'
import PlanAlertModal from './PlanAlertModal.vue'
import DataGapAlertModal from './DataGapAlertModal.vue'
import DataSourceBanner from './DataSourceBanner.vue'
import StatusBar from './StatusBar.vue'
import { useAlertStore } from '@/stores/alert'
import { useGapAlertStore } from '@/stores/gapAlert'
import { useChatStore } from '@/stores/chat'
import { useHoldingsStore } from '@/stores/holdings'
import { marketWS } from '@/api/ws'

const AiChatPanel = defineAsyncComponent(() => import('./AiChatPanel.vue'))

const route = useRoute()
const pageTitle = computed(() => (route.meta?.title as string) || '')
const chatStore = useChatStore()
// 面板开关由 chat store 持有：个股详情页「分时分析」快捷入口需主动打开面板
const aiOpen = computed(() => chatStore.panelOpen)

const alertStore = useAlertStore()
const gapAlertStore = useGapAlertStore()
const holdingsStore = useHoldingsStore()
const unsubscribeAccount: Array<() => void> = []
onMounted(() => {
  unsubscribeAccount.push(
    marketWS.on('account_changed', message => {
      if (message?.type === 'invalidate') holdingsStore.resetAccount(false)
    }),
    marketWS.on('reconnected', () => holdingsStore.resetAccount(false)),
  )
  alertStore.init()      // 订阅交易计划触发提醒（29-SPEC）
  gapAlertStore.init()   // 数据补充告警：重启后检测漏采数据并告知（46-SPEC）
})
onBeforeUnmount(() => unsubscribeAccount.splice(0).forEach(off => off()))

function toggleAI() {
  chatStore.togglePanel()
}
</script>

<template>
  <div class="app-shell">
    <!-- 左侧菜单（AI 开关集成在内） -->
    <Sidebar :ai-open="aiOpen" @toggle-ai="toggleAI" />

    <!-- 中间内容 + AI 面板 (flex 并排) -->
    <div class="main-area" :class="{
      'main-area--data-center': route.name === 'data-center',
      'main-area--impact-factors': route.name === 'impact-factors',
    }">
      <div class="main">
        <MainHeader :title="pageTitle" />
        <!-- 数据源未连接提示条（spec 95 §2.5）：全局可见，不阻断页面渲染与轮询 -->
        <DataSourceBanner />
        <PlanAlertModal />
        <main class="main-content" aria-label="主内容">
          <!-- KeepAlive 缓存所有菜单页：切页保留原页面状态（扫描结果/轮询进度/滚动位置等）。
               详情页（/stock/:code 动态路由）不缓存——KeepAlive 以组件 name 为 key，
               缓存后不同股票复用同一实例会串数据（A 切走再点 B 仍显示 A）。 -->
          <router-view v-slot="{ Component }">
            <KeepAlive
              :include="[
                'HoldingsPage', 'MarketPage', 'PatternRadarPage', 'StrategyPage',
                'PlansPage', 'BriefPage', 'ReviewPage',
                'TrainingPage', 'SettingsPage',
              ]"
            >
              <component :is="Component" />
            </KeepAlive>
          </router-view>
        </main>
      </div>

      <!-- AI 聊天面板（同屏并排） -->
      <AiChatPanel v-if="aiOpen" @close="toggleAI" />
    </div>

    <!-- 交易计划触发提醒（全局，29-SPEC） -->
    <!-- 数据补充提醒（全局，46-SPEC）：重启后漏采数据待手动补充 -->
    <DataGapAlertModal />

    <!-- 底部操作状态栏（全局，操作历史） -->
    <StatusBar />
  </div>
</template>

<style scoped>
.app-shell {
  display: flex;
  height: 100vh;
  overflow: hidden;
}

.main-area {
  flex: 1;
  display: flex;
  min-width: 0;
}

.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.main-content {
  flex: 1;
  overflow-y: auto;
  overflow-x: auto; /* P2-5：窄屏内容过宽时给出滚动条，而非静默裁切 */
  padding: var(--space-3) var(--space-4); /* 减小内边距：12px 16px */
  padding-bottom: 48px; /* 为底部状态栏预留空间 */
}

.main-area--data-center .main-content {
  min-height: 0;
  overflow: clip;
}

@media (min-width: 1080px) {
  .main-area--data-center :deep(.ai-panel),
  .main-area--impact-factors :deep(.ai-panel) {
    position: relative;
    inset: auto;
    height: calc(100vh - 48px);
    max-width: min(42%, calc(100% - 480px));
    box-shadow: none;
  }
}
</style>
