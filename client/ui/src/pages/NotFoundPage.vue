<script setup lang="ts">
defineOptions({ name: 'NotFoundPage' })
/**
 * 404 页面（六轮全量审查 P3）
 *
 * 此前 router 没有 catch-all 路由，访问未知路径时内容区只剩外壳（空白）。
 * 本页给出明确 404 提示与返回首页入口。
 */
import { useRouter } from 'vue-router'

const router = useRouter()

function goHome() {
  router.push('/')
}
</script>

<template>
  <div class="not-found">
    <div class="nf-code">404</div>
    <div class="nf-title">页面不存在</div>
    <div class="nf-desc">你访问的地址没有对应的页面，可能链接已失效或输入有误。</div>
    <button class="nf-back" @click="goHome">返回首页</button>
  </div>
</template>

<style scoped>
.not-found {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 80px 20px;
  text-align: center;
}
.nf-code {
  font-size: var(--text-3xl);
  font-weight: 700;
  color: var(--color-text-muted);
  line-height: 1;
}
.nf-title {
  font-size: var(--text-lg);
  font-weight: 600;
  color: var(--color-text);
}
.nf-desc {
  font-size: var(--text-base);
  color: var(--color-text-secondary);
}
.nf-back {
  margin-top: 8px;
  padding: 7px 20px;
  border: none;
  border-radius: var(--radius-md);
  background: var(--color-primary);
  color: #fff;
  font-size: var(--text-base);
  cursor: pointer;
}
.nf-back:hover {
  background: var(--color-primary-hover);
}
</style>
