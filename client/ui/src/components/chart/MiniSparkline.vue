<script setup lang="ts">
/**
 * 迷你分时图 (Sparkline) — 波动曲线 + 0% 参考线
 */
const props = withDefaults(defineProps<{
  prices: number[]
  preClose?: number  // 昨收价（0% 基准线）
  width?: number
  height?: number
}>(), {
  width: 80,
  height: 28,
  preClose: undefined,
})

function path(): string {
  const p = props.prices
  if (!p || p.length < 2) return ''
  const min = Math.min(...p)
  const max = Math.max(...p)
  const range = max - min || 1
  const stepX = props.width / (p.length - 1)
  return p.map((v, i) => {
    const x = i * stepX
    const y = props.height - ((v - min) / range) * props.height
    return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`
  }).join(' ')
}

/** 0% 线的 Y 坐标（昨收价在价格范围中的位置） */
function zeroLineY(): number | null {
  const p = props.prices
  if (!p || p.length < 2 || props.preClose == null) return null
  const min = Math.min(...p)
  const max = Math.max(...p)
  const range = max - min || 1
  // 如果昨收价不在价格范围内，不画线
  if (props.preClose < min || props.preClose > max) return null
  return props.height - ((props.preClose - min) / range) * props.height
}

const color = () => {
  const p = props.prices
  if (!p || p.length < 2) return '#999'
  return p[p.length - 1] >= p[0] ? '#e74c3c' : '#27ae60'
}
</script>

<template>
  <svg :width="width" :height="height" :viewBox="`0 0 ${width} ${height}`" class="sparkline">
    <!-- 0% 参考线（昨收价） -->
    <line
      v-if="zeroLineY() !== null"
      :x1="0" :y1="zeroLineY()!" :x2="width" :y2="zeroLineY()!"
      stroke="#999" stroke-width="0.8" stroke-dasharray="3,2" opacity="0.6"
    />
    <!-- 价格曲线 -->
    <path v-if="prices && prices.length >= 2" :d="path()" :stroke="color()" fill="none" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" />
  </svg>
</template>

<style scoped>
.sparkline {
  display: inline-block;
  vertical-align: middle;
}
</style>
