import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

const backendUrl = process.env.QTRADER_VITE_BACKEND_URL ?? 'http://127.0.0.1:5858'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  server: {
    // 本地界面可代理无鉴权的业务 API，只在 IPv4 回环监听。
    host: '127.0.0.1',
    strictPort: true,
    port: 5173,
    watch: {
      ignored: ['**/coverage/**'],
    },
    proxy: {
      '/api': {
        target: backendUrl,
        changeOrigin: true,
      },
      '/ws': {
        target: backendUrl,
        ws: true,  // 行情实时推送 WebSocket（spec 21）
      },
    },
  },
  build: {
    outDir: resolve(__dirname, '..', 'static'),
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks: {
          'echarts-vendor': ['echarts'],
          'vue-vendor': ['vue', 'vue-router', 'pinia'],
        },
      },
    },
  },
})
