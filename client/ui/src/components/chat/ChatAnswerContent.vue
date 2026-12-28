<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { lexer, type Token } from 'marked'
import MarkdownRender from 'markstream-vue'
import type { ChatChart, ChatDelivery } from '@/types'

const props = defineProps<{ content: string; chart?: ChatChart | null; outcomes?: ChatDelivery['outcomes']
  presentation?: ChatDelivery['presentation'] }>()
const ChatAnswerChart = defineAsyncComponent(() => import('./ChatAnswerChart.vue'))
const copyStatus = ref('')
watch(() => props.content, () => { copyStatus.value = '' })

async function copyAnswer() {
  try {
    await navigator.clipboard.writeText(props.content)
    copyStatus.value = '已复制'
  } catch {
    copyStatus.value = '复制失败，请选中正文复制'
  }
}

const excerpts = computed(() => {
  const value = props.presentation
  if (value?.version !== 1 || !Array.isArray(value.excerpts) || !props.content || !value.excerpts.length) return null
  if (!value.excerpts.every(item => item && typeof item.text === 'string' && item.text.trim()
    && props.content.includes(item.text) && Number.isInteger(item.task_id) && ['lead', 'gap'].includes(item.role))) return null
  return value.excerpts.map(item => item.text).join('\n\n') === props.content ? null : value.excerpts
})

/** 只摘取正文中的纯文字；保留引用、代码和其他 Markdown 的完整渲染。 */
function paragraphText(block: Token | undefined, label?: string): string {
  if (!block || !('tokens' in block) || !block.tokens?.length) return ''
  let tokens: Token[] = block.tokens
  if (label) {
    if (tokens[0].type !== 'strong' || tokens[0].text !== label) return ''
    tokens = tokens.slice(1)
  }
  return tokens.every(token => token.type === 'text' && !token.tokens?.length)
    ? tokens.map(token => token.raw).join('').trim() : ''
}

const preview = computed(() => {
  const { content, outcomes, chart } = props
  if (props.presentation || chart || !content) return null
  const outcome = outcomes?.[0]
  if (outcomes?.length && (outcomes.length !== 1 || outcome?.kind !== 'analysis'
    || !['completed', 'partial'].includes(outcome.status))) return null

  const hasOutlook = content.includes('**观察时点**')
  if (!hasOutlook && (outcome?.status !== 'completed' || content.length < 360)) return null
  const blocks = lexer(content).filter(block => block.type !== 'space')
  let lead = ''
  let observation: { time: string; confirm: string; weaken: string } | undefined
  if (hasOutlook) {
    const checkpoints = blocks.filter(block => block.type === 'paragraph' && paragraphText(block, '观察时点'))
    if (checkpoints.length !== 1) return null
    const index = blocks.indexOf(checkpoints[0])
    const list = blocks[index + 1]
    if (blocks[index - 1]?.type !== 'paragraph' || list?.type !== 'list' || list.items.length !== 2) return null
    const [positive, negative] = list.items
    if (positive.tokens.length !== 1 || negative.tokens.length !== 1) return null
    const confirm = paragraphText(positive.tokens[0], '延续条件')
    const weaken = paragraphText(negative.tokens[0], '转弱信号')
    if (!confirm || !weaken) return null
    observation = { time: paragraphText(checkpoints[0], '观察时点'), confirm, weaken }
    lead = paragraphText(blocks[index - 1])
  } else if (blocks.length > 1 && blocks[0].type === 'paragraph') {
    lead = paragraphText(blocks[0]) || paragraphText(blocks[0], '投资建议')
  }
  if (!lead) return null
  // 观点和同一句里的依据始终同时可见，划分只影响排版。
  const split = lead.match(/^([^。！？：\n]{2,48})([：。！？])\s*([\s\S]+)$/u)
  let title = observation ? '走势判断' : '分析结论'
  let context = lead
  if (split) {
    title = split[1] + (split[2] === '：' ? '' : split[2])
    context = split[3]
  } else if (lead.length <= 48) {
    title = lead
    context = ''
  }
  return { title, context, observation, partial: outcome?.status === 'partial' }
})

const body = computed(() => {
  const content = props.content || ''
  const index = props.chart ? content.indexOf('\n\n') : -1
  const lead = content.slice(0, index)
  // 代码块等具有结构的正文保持完整。图表仅在首个可独立阅读的段落后插入。
  if (index < 0 || /(^|\n)\s*(?:\x60{3,}|~{3,}|[-*+] |>\s|\|)/u.test(lead)) {
    return { lead: content, detail: '' }
  }
  return { lead, detail: content.slice(index + 2) }
})
</script>

<template>
  <div v-if="excerpts || preview" class="answer-reader">
    <div v-if="excerpts" class="answer-preview">
      <div v-for="item in excerpts" :key="item.task_id + '-' + item.role" :class="'answer-' + item.role">
        <MarkdownRender mode="chat" :content="item.text" :final="true" />
      </div>
    </div>
    <div v-else-if="preview" class="answer-preview">
      <h3>{{ preview.title }}</h3>
      <p v-if="preview.context" class="answer-context">{{ preview.context }}</p>
      <template v-if="preview.observation">
        <div class="answer-checkpoint">
          <span>观察时点</span>
          <strong>{{ preview.observation.time }}</strong>
        </div>
        <dl class="answer-conditions">
          <dt>延续条件</dt><dd>{{ preview.observation.confirm }}</dd>
          <dt>转弱信号</dt><dd>{{ preview.observation.weaken }}</dd>
        </dl>
      </template>
    </div>
    <ChatAnswerChart v-if="chart" :chart="chart" />
    <details :key="content" class="answer-full">
      <summary>
        <span class="when-closed">查看完整回答</span><span class="when-open">返回摘要</span>
        <span v-if="preview?.partial || outcomes?.some(item => item.status === 'partial')" class="answer-coverage">部分完成</span>
      </summary>
      <MarkdownRender mode="chat" :content="content" :final="true" />
    </details>
  </div>
  <div v-else>
    <MarkdownRender v-if="body.lead" mode="chat" :content="body.lead" :final="true" />
    <ChatAnswerChart v-if="chart" :chart="chart" />
    <MarkdownRender v-if="body.detail" mode="chat" :content="body.detail" :final="true" />
  </div>
  <div v-if="content" class="answer-copy">
    <button type="button" aria-label="复制完整回答" @click="copyAnswer">复制全文</button>
    <span role="status">{{ copyStatus }}</span>
  </div>
</template>

<style scoped>
.answer-copy { display: flex; align-items: center; gap: var(--space-2); margin-top: var(--space-2); }
.answer-copy button {
  appearance: none;
  padding: 4px 0;
  border: 0;
  background: transparent;
  color: var(--color-text-secondary);
  font: inherit;
  font-size: var(--text-sm);
  cursor: pointer;
}
.answer-copy button:hover { color: var(--color-primary); }
.answer-copy button:focus-visible { outline: 2px solid currentColor; outline-offset: 2px; }
.answer-copy span { color: var(--color-text-secondary); font-size: var(--text-sm); }
.answer-reader {
  min-width: 0;
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}
.answer-preview > div + div { margin-block-start: var(--space-2); }
.answer-lead { font-weight: 600; }
.answer-gap { color: var(--color-text-secondary); }
.answer-preview h3 {
  margin: 0;
  color: var(--color-text);
  font-size: var(--text-lg);
  font-weight: 650;
  line-height: 1.5;
}
.answer-preview .answer-context {
  margin: 6px 0 0;
  color: var(--color-text-secondary);
  font-size: var(--text-md);
  line-height: 1.7;
}
.answer-checkpoint {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 12px;
  margin-top: var(--space-4);
  padding-top: var(--space-3);
  border-top: 1px solid var(--color-border);
}
.answer-checkpoint span, .answer-conditions dt, .answer-coverage {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.answer-checkpoint strong { font-size: var(--text-md); font-weight: 600; }
.answer-conditions {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  align-items: baseline;
  gap: var(--space-2) var(--space-3);
  margin: var(--space-2) 0 0;
}
.answer-conditions dd {
  margin: 0;
  font-size: var(--text-md);
  line-height: 1.65;
}
.answer-full { margin-top: var(--space-3); border-top: 1px solid var(--color-border); }
.answer-full > summary {
  width: fit-content;
  max-width: 100%;
  padding: var(--space-2) 2px;
  cursor: pointer;
  color: var(--color-primary);
  font-size: var(--text-base);
  font-weight: 600;
}
.answer-full > summary:focus-visible { outline: 2px solid currentColor; outline-offset: 2px; }
.answer-coverage { margin-inline-start: var(--space-2); font-weight: 400; }
.when-open, .answer-full[open] .when-closed,
.answer-reader:has(> .answer-full[open]) > .answer-preview { display: none; }
.answer-full[open] { margin-top: 0; border-top: 0; }
.answer-full[open] .when-open { display: inline; }
</style>
