<script setup lang="ts">
import { ref, useId } from 'vue'

const headingId = useId()
const dialog = ref<HTMLDialogElement | null>(null)
const charts = ref<string[]>([])
const drawing = ref(false)
const failed = ref(false)

const sections = [
  {
    title: '执行步骤',
    flow: `flowchart TB
  accTitle: 执行步骤
  accDescr: 先核验交易日和日线覆盖，再查 MySQL。库内有缺口时先读本地文件，必要时启动通达信按日下载。文件稳定后补入缺失时点并回读。
  start["选中交易日并补齐<br/>或日线验收后自动运行"]
  gaps["核验日线覆盖<br/>检查 MySQL 缺口"]
  complete["记录库内已齐全"]
  files["检查本地分钟文件"]
  download["启动或复用通达信<br/>按日下载缺失周期"]
  verify["文件稳定后补写缺失时点<br/>回读 MySQL"]
  start --> gaps
  gaps -->|已齐全| complete
  gaps -->|有缺口| files
  files -->|齐全| verify
  files -->|缺少| download --> verify
  classDef action fill:#edf4fd,stroke:#a5bfdd,color:#183658
  classDef finish fill:#e7f5ef,stroke:#8bbca5,color:#204b39
  class start,gaps,files,download action
  class complete,verify finish`,
  },
  {
    title: '兜底逻辑',
    flow: `flowchart TB
  accTitle: 兜底逻辑
  accDescr: 客户端忙或正在写盘时稍后重查。出现扫码窗时关闭并重新登录一次。遇到启动、数据或日线覆盖问题时提示原因，遇到来源冲突时保留原记录。
  wait["文件正在写入或客户端忙<br/>等待后重查"]
  scan["出现扫码窗<br/>关闭后重新登录一次"]
  unavailable["日线未达标、启动异常或仍缺数据<br/>提示原因，保留缺口"]
  conflict["时点被其他来源占用<br/>保留原记录，显示冲突"]
  wait ~~~ scan ~~~ unavailable ~~~ conflict
  classDef note fill:#fff8ed,stroke:#dcc5a3,color:#524028
  class wait,scan,unavailable,conflict note`,
  },
]

async function openFlow(): Promise<void> {
  const modal = dialog.value
  if (!modal || modal.open) return
  modal.showModal()
  if (charts.value.length || drawing.value) return
  drawing.value = true
  failed.value = false
  try {
    const { default: mermaid } = await import('mermaid')
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      theme: 'neutral',
      flowchart: { htmlLabels: false, nodeSpacing: 16, rankSpacing: 16, padding: 10 },
    })
    const rendered = await Promise.all(sections.map(async ({ flow }, index) =>
      (await mermaid.render(`minute-flow-${headingId}-${index}`, flow)).svg,
    ))
    charts.value = rendered
  } catch {
    failed.value = true
  } finally {
    drawing.value = false
  }
}
</script>

<template>
  <button type="button" class="flow-button" data-action="minute-flow" aria-haspopup="dialog" @click="openFlow">
    执行流程
  </button>
  <dialog ref="dialog" class="flow-dialog" :aria-labelledby="headingId">
    <header class="flow-heading">
      <h2 :id="headingId">盘后分钟执行流程</h2>
      <form method="dialog">
        <button class="flow-button" autofocus>关闭</button>
      </form>
    </header>
    <div class="flow-body">
      <p v-if="drawing" role="status">正在绘制流程…</p>
      <p v-else-if="failed" role="alert">流程图加载失败，请关闭后重试。</p>
      <div v-else-if="charts.length" class="flow-grid">
        <section v-for="({ title }, index) in sections" :key="title" class="flow-section">
          <h3>{{ title }}</h3>
          <!-- 流程图来自本组件中的固定 Mermaid 定义。 -->
          <div class="flow-chart" v-html="charts[index]"></div>
        </section>
      </div>
    </div>
  </dialog>
</template>

<style scoped>
.flow-dialog {
  inline-size: min(940px, calc(100% - 2rem));
  max-block-size: calc(100dvh - 2rem);
  margin: auto;
  padding: 0;
  overflow: auto;
  color: var(--color-text);
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
}
.flow-dialog:modal { overscroll-behavior: contain; }
.flow-dialog::backdrop {
  background: rgb(10 23 40 / 50%);
  overflow: hidden;
  overscroll-behavior: contain;
}
.flow-heading {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border-bottom: 1px solid var(--color-border);
  background: var(--color-surface);
}
.flow-heading h2 { font-size: var(--text-lg); }
.flow-body { padding: var(--space-4); }
.flow-grid { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: var(--space-4); }
.flow-section {
  padding: var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
}
.flow-section h3 { margin-bottom: var(--space-2); font-size: var(--text-md); }
.flow-chart :deep(svg) { display: block; margin-inline: auto; }
.flow-button {
  min-height: 34px;
  padding: 0 var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font: inherit;
  cursor: pointer;
  white-space: nowrap;
}
.flow-button:hover { background: var(--color-surface-hover); }
@media (max-width: 660px) {
  .flow-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
