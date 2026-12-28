<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { getConceptDirectory, getConceptPool, saveConceptPool, type ConceptPoolSettings, type RotationConcept } from '@/api/settings'
import { sectorRotationError } from '@/api/sectorRotation'
import Card from '@/components/common/Card.vue'

const state = ref<ConceptPoolSettings>()
const draft = ref<RotationConcept[]>([])
const directory = ref<RotationConcept[]>()
const search = ref('')
const selected = ref('')
const busy = ref(false)
const issue = ref('')
const message = ref('')
const options = computed(() => (directory.value ?? []).filter(board => !draft.value.some(item => item.code === board.code)
  && (board.name + board.code).toLowerCase().includes(search.value.trim().toLowerCase())))
const dirty = computed(() => {
  const saved = state.value?.scheduled ?? []
  return draft.value.length !== saved.length || draft.value.some(board => !saved.some(item => item.code === board.code))
})

function apply(value: ConceptPoolSettings) {
  state.value = value
  draft.value = [...value.scheduled]
}
async function load() {
  busy.value = true
  issue.value = ''
  message.value = ''
  try {
    const response = await getConceptPool()
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '概念池未返回')
    apply(response.data)
  } catch (err) { issue.value = sectorRotationError(err, '读取概念池失败') }
  finally { busy.value = false }
}
async function loadDirectory() {
  busy.value = true
  issue.value = ''
  try {
    const response = await getConceptDirectory()
    if (response.code !== 200 || !Array.isArray(response.data)) throw new Error(response.msg || '概念目录未返回')
    directory.value = response.data
  } catch (err) { issue.value = sectorRotationError(err, '读取概念目录失败') }
  finally { busy.value = false }
}
function add() {
  const next = options.value.find(board => board.code === selected.value)
  if (next) draft.value.push(next)
  selected.value = ''
  message.value = ''
}
async function save() {
  if (!state.value || !draft.value.length || !dirty.value || busy.value) return
  busy.value = true
  issue.value = ''
  try {
    const response = await saveConceptPool(draft.value.map(row => row.code), state.value.effective_date, state.value.revision)
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '保存概念池失败')
    apply(response.data)
    message.value = '已保存，将于 ' + response.data.effective_date + ' 生效'
  } catch (err) { issue.value = sectorRotationError(err, '保存概念池失败') }
  finally { busy.value = false }
}
onMounted(load)
</script>

<template>
  <Card title="公共重点概念池">
    <p v-if="issue" role="alert">{{ issue }} <button type="button" :disabled="busy" @click="load">重新读取名单</button></p>
    <p v-if="!state && busy" role="status">正在读取概念池…</p>
    <form v-if="state" class="pool-form" @submit.prevent="save">
      <p>当前生效 {{ state.current.length }} 个概念 · {{ state.current.map(board => board.name).join('、') }}</p>
      <fieldset :disabled="busy">
        <legend>{{ state.effective_date }} 起生效的名单</legend>
        <ul class="pool-list"><li v-for="board in draft" :key="board.code">{{ board.name }} <small>{{ board.code }}</small>
          <button type="button" :aria-label="'移除' + board.name + board.code" @click="draft = draft.filter(item => item.code !== board.code); message = ''">移除</button>
        </li></ul>
        <button v-if="!directory" type="button" @click="loadDirectory">从东方财富目录添加</button>
        <div v-else class="pool-add">
          <div><label for="concept-search">筛选概念名称或代码</label><input id="concept-search" v-model="search" type="search"></div>
          <div><label for="concept-candidate">可添加的概念</label>
            <select id="concept-candidate" v-model="selected"><option value="">请选择</option>
              <option v-for="board in options" :key="board.code" :value="board.code">{{ board.name }} · {{ board.code }}</option>
            </select>
          </div>
          <button type="button" :disabled="!options.some(board => board.code === selected)" @click="add">添加</button>
        </div>
        <p v-if="!draft.length">名单至少需要一个概念。</p>
        <button type="submit" :disabled="!dirty || !draft.length">保存名单</button>
      </fieldset>
      <p v-if="message" role="status">{{ message }}</p>
    </form>
  </Card>
</template>

<style scoped>
.pool-form, fieldset { display: grid; gap: var(--space-3); }
fieldset { min-width: 0; border: 0; padding: 0; }
legend { padding: var(--space-2) 0; font-weight: 600; }
.pool-list, .pool-add { display: flex; flex-wrap: wrap; align-items: end; gap: var(--space-3); }
.pool-list { list-style: none; padding: 0; margin: 0; }
.pool-list li { padding: var(--space-1) var(--space-2); background: var(--color-surface-hover); }
.pool-list small { color: var(--color-text-secondary); }
.pool-form label { display: block; }
.pool-form button { justify-self: start; }
.pool-form button, .pool-form input, .pool-form select { font: inherit; color: inherit; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-sm); padding: 4px 8px; }
</style>
