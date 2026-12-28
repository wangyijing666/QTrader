import { defineConfig } from 'vitest/config'
import type { CoverageOptions } from 'vitest/node'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

const v8Options = {
  reporter: ['text', 'html', 'lcov'],
  include: ['src/**/*.ts', 'src/**/*.vue'],
  exclude: [
    'src/**/*.test.ts',
    'src/**/*.d.ts',
    'src/main.ts',
    'src/router.ts',
    // 豁免：纯样式/图标/第三方 wrapper
    'src/components/icons/**',
    'src/components/common/Spinner.vue',
    'src/components/common/Card.vue',
    'src/components/common/Modal.vue',
  ],
  thresholds: {
    statements: 70,
    branches: 50,
    functions: 70,
    lines: 70,
  },
} satisfies Omit<CoverageOptions<'v8'>, 'provider'>

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  test: {
    globals: true,
    environment: 'happy-dom',
    include: ['src/**/*.test.ts', 'src/**/*.test.tsx'],
    coverage: {
      ...v8Options,
      provider: 'custom',
      customProviderModule: './vitest-coverage-v8.ts',
    },
  },
})
