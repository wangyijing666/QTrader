import { createRouter, createWebHistory, type RouteLocationNormalized } from 'vue-router'
import { abortPendingReads } from '@/api/client'

function reportRouteProps({ query }: RouteLocationNormalized): { reportDate?: string } {
  return { reportDate: typeof query.date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(query.date) ? query.date : undefined }
}

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      alias: '/holdings',
      name: 'holdings',
      component: () => import('@/pages/HoldingsPage.vue'),
      meta: { title: '持仓' },
    },
    {
      path: '/stock/:code',
      name: 'stock-detail',
      component: () => import('@/pages/StockDetailPage.vue'),
      meta: { title: '个股详情' },
    },
    {
      path: '/market',
      name: 'market',
      component: () => import('@/pages/MarketPage.vue'),
      meta: { title: '行情' },
    },
    {
      path: '/sector-rotation',
      name: 'sector-rotation',
      component: () => import('@/pages/SectorRotationPage.vue'),
      meta: { title: '板块轮动' },
    },
    {
      path: '/impact-factors',
      name: 'impact-factors',
      component: () => import('@/pages/ImpactFactorsPage.vue'),
      meta: { title: '影响因子' },
    },
    {
      path: '/patterns',
      name: 'patterns',
      component: () => import('@/pages/PatternRadarPage.vue'),
      meta: { title: '形态雷达' },
    },
    {
      path: '/strategy',
      name: 'strategy',
      component: () => import('@/pages/StrategyPage.vue'),
      meta: { title: '策略' },
    },
    {
      path: '/plans',
      name: 'plans',
      component: () => import('@/pages/PlansPage.vue'),
      meta: { title: '交易计划' },
    },
    {
      path: '/brief',
      name: 'brief',
      component: () => import('@/pages/BriefPage.vue'),
      props: reportRouteProps,
      meta: { title: '盘前晨报' },
    },
    {
      path: '/review',
      name: 'review',
      component: () => import('@/pages/ReviewPage.vue'),
      props: reportRouteProps,
      meta: { title: '盘后复盘' },
    },
    {
      path: '/data-center',
      name: 'data-center',
      component: () => import('@/pages/DataCenterPage.vue'),
      meta: { title: '数据中心' },
    },
    {
      path: '/cron',
      redirect: { name: 'data-center', query: { dataset: 'overview' } },
    },
    {
      path: '/training',
      name: 'training',
      component: () => import('@/pages/TrainingPage.vue'),
      meta: { title: 'AI训练营' },
    },
    {
      path: '/sim',
      name: 'sim',
      component: () => import('@/pages/SimPage.vue'),
      meta: { title: '模拟盘' },
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('@/pages/SettingsPage.vue'),
      meta: { title: '设置' },
    },
    {
      path: '/logs',
      name: 'logs',
      component: () => import('@/pages/LogsPage.vue'),
      meta: { title: '日志' },
    },
    {
      // ⚠️ 路径**不能**用 `/metrics`：Flask 已有 `@app.route("/metrics")` 返回 Prometheus
      // 文本（client/app/server.py:160），同名会让「直接访问 / 按 F5」拿到纯文本而非页面
      // （点侧边栏能进是因为客户端路由不发请求，属只在真 HTTP 下才暴露的遮蔽）。
      // 守卫测试：tests/test_spa_route_no_collision.py
      path: '/observability',
      name: 'observability',
      component: () => import('@/pages/MetricsPage.vue'),
      meta: { title: '指标看板' },
    },
    // spec 89：研报知识库（RAG 混合检索）。路径用 `/knowledge` ——
    // 后端 API 在 `/api/local/kb/*`，与页面路径不同名，无遮蔽风险
    // （守卫测试：tests/test_spa_route_no_collision.py 会自动纳管这条）。
    {
      path: '/knowledge',
      name: 'knowledge',
      component: () => import('@/pages/KnowledgePage.vue'),
      meta: { title: '知识库' },
    },
    // spec 43：Agent 记忆知识库（用户自己的结论 / 规则 / 教训）。
    // 后端 API 在 `/api/local/memory/*`，与页面路径 `/memory` 不同名，无遮蔽风险。
    {
      path: '/memory',
      name: 'memory',
      component: () => import('@/pages/MemoryPage.vue'),
      meta: { title: '记忆库' },
    },
    // catch-all：未知路径兜底到 404 页（六轮审查 P3：此前内容区整片空白）
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: () => import('@/pages/NotFoundPage.vue'),
      meta: { title: '页面不存在' },
    },
  ],
})

router.beforeEach(() => {
  abortPendingReads()
})

router.afterEach((to, _from, failure) => {
  if (!failure) document.title = to.meta.title ? `${to.meta.title} · QTrader` : 'QTrader'
})

export default router
