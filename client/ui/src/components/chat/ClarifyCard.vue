<script setup lang="ts">
defineOptions({ name: 'ClarifyCard' })
/** 澄清卡收集用户答复；服务端按标识找到原子问题。 */
import { ref } from 'vue'
import type { ClarifyRequest } from '@/types'

const props = defineProps<{
  clarify: ClarifyRequest
  disabled?: boolean
}>()

const emit = defineEmits<{
  (e: 'select', command: string): void
  (e: 'reply', answer: string, id: string): void
}>()

const chosen = ref<string | null>(null)
const answer = ref('')

function submitReply() {
  if (props.disabled || !props.clarify.id || !answer.value.trim()) return
  emit('reply', answer.value.trim(), props.clarify.id)
  answer.value = ''
}

function pick(command: string) {
  if (props.disabled || chosen.value) return
  if (props.clarify.id) {
    emit('reply', command, props.clarify.id)
    return
  }
  chosen.value = command
  emit('select', command)
}
</script>

<template>
  <div class="clarify-card">
    <header class="cl-head">
      <span class="cl-title">需要确认你的意图</span>
    </header>

    <p v-if="clarify.task_question" class="cl-hint">待继续：{{ clarify.task_question }}</p>
    <p class="cl-question">{{ clarify.question }}</p>

    <div
      v-if="clarify.options.length" class="cl-options" role="group"
      :aria-label="clarify.model_suggested ? '你可能想问' : '可选答复'"
    >
      <span v-if="clarify.model_suggested" class="cl-suggestions-label">你可能想问</span>
      <button
        v-for="opt in clarify.options"
        :key="opt.command"
        type="button"
        class="cl-option"
        :class="{ chosen: chosen === opt.command }"
        :disabled="disabled || !!chosen"
        @click="pick(opt.command)"
      >
        {{ opt.label }}
      </button>
    </div>

    <form v-if="clarify.id" class="cl-reply" @submit.prevent="submitReply">
      <input
        v-model="answer"
        name="answer"
        :aria-label="clarify.question"
        :placeholder="clarify.options.length ? '也可以用自己的话说明' : '补充这项信息'"
        :disabled="disabled"
      />
      <button type="submit" class="cl-option" :disabled="disabled || !answer.trim()">继续此项</button>
    </form>

    <p v-if="!clarify.id && clarify.allow_free_input" class="cl-hint">
      都不是？直接在下方输入框描述即可。
    </p>
  </div>
</template>

<style scoped>
.clarify-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
}

.cl-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--text-sm);
}

.cl-title {
  font-weight: 600;
}

.cl-question {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--color-text-secondary);
}

.cl-options {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.cl-suggestions-label {
  flex-basis: 100%;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}

.cl-reply {
  display: flex;
  gap: var(--space-2);
}

.cl-reply input {
  flex: 1;
  min-width: 0;
  padding: 6px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: inherit;
  font: inherit;
}

.cl-option {
  padding: 6px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
  background: var(--color-surface);
  color: inherit;
  font-size: var(--text-sm);
  font-family: inherit;
  cursor: pointer;
}

.cl-option:hover:not(:disabled) {
  border-color: var(--color-primary);
}

.cl-option.chosen {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.cl-option:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.cl-hint {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}
</style>
