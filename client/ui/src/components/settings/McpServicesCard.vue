<script setup lang="ts">
import { onMounted, onUnmounted, reactive, ref } from 'vue'
import { getMcpStatus, retryMcpServer } from '@/api/settings'
import type { McpServerStatus, McpStatus } from '@/api/settings'
import Card from '@/components/common/Card.vue'

const labels: Record<McpServerStatus['status'], string> = {
  idle: '未连接',
  connecting: '正在连接',
  ready: '发现成功',
  failed: '发现失败',
}
const panel = ref<McpStatus | null | undefined>(undefined)
const loadError = ref('')
const retryError = ref('')
const retrying = reactive(new Set<string>())
let timer: number | undefined
let revision = 0
let disposed = false

async function load(): Promise<void> {
  if (disposed) return
  window.clearTimeout(timer)
  const current = ++revision
  try {
    const response = await getMcpStatus()
    if (current !== revision) return
    if (response.code !== 200) throw new Error('读取 MCP 状态失败')
    panel.value = response.data
    loadError.value = ''
  } catch {
    if (current === revision) loadError.value = '读取 MCP 状态失败'
  } finally {
    if (current === revision && panel.value?.servers?.some(server => server.status === 'connecting')) {
      timer = window.setTimeout(load, 2000)
    }
  }
}

function isConnecting(server: McpServerStatus): boolean {
  return server.status === 'connecting' || retrying.has(server.name)
}

async function retry(server: McpServerStatus): Promise<void> {
  if (isConnecting(server)) return
  retrying.add(server.name)
  retryError.value = ''
  try {
    const response = await retryMcpServer(server.name)
    if (response.code !== 202) throw new Error('未能发起连接')
    await load()
  } catch {
    retryError.value = `${server.label}未能发起连接，请刷新状态后重试`
  } finally {
    retrying.delete(server.name)
  }
}

onMounted(load)
onUnmounted(() => {
  disposed = true
  revision++
  window.clearTimeout(timer)
})
</script>

<template>
  <Card title="MCP 服务">
    <template #extra>
      <button type="button" class="btn-ghost" @click="load">刷新状态</button>
    </template>

    <p v-if="loadError || retryError" class="mcp-error" role="alert">{{ loadError || retryError }}</p>
    <p v-if="panel === undefined && !loadError" class="mcp-muted">正在读取状态</p>
    <p v-else-if="panel?.enabled === false" class="mcp-muted">MCP 已停用</p>
    <ul v-else-if="panel?.servers?.length" class="mcp-list">
      <li v-for="server in panel.servers" :key="server.name" class="mcp-row">
        <div class="mcp-service">
          <strong>{{ server.label }}</strong>
          <div :class="server.status === 'failed' ? 'mcp-error' : 'mcp-muted'" role="status">
            {{ labels[server.status] }}
            <template v-if="server.status === 'ready'"> · {{ server.tool_count }} 个可用工具</template>
            <template v-if="server.message"> · {{ server.message }}</template>
          </div>
        </div>
        <button
          type="button"
          class="btn-ghost mcp-retry"
          data-test="mcp-retry"
          :aria-label="`重试连接 ${server.label}`"
          :aria-disabled="isConnecting(server) || undefined"
          @click="retry(server)"
        >重试连接</button>
      </li>
    </ul>
    <p v-else-if="!loadError" class="mcp-muted">暂无 MCP 服务</p>
  </Card>
</template>

<style scoped>
.mcp-list {
  list-style: none;
  padding: 0;
  margin: 0;
}
.mcp-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
}
.mcp-row + .mcp-row {
  border-top: 1px solid var(--color-border);
  margin-top: var(--space-3);
  padding-top: var(--space-3);
}
.mcp-service {
  min-width: 0;
  overflow-wrap: anywhere;
}
.mcp-muted {
  color: var(--color-text-secondary);
}
.mcp-error {
  color: var(--color-danger);
}
.mcp-retry {
  flex-shrink: 0;
}
.mcp-retry[aria-disabled="true"] {
  opacity: 0.6;
  cursor: default;
}
</style>
