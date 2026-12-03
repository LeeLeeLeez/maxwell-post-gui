import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 开发时前端 5179，API 代理到本地后端 8771；
// 生产构建产物输出到 web/dist，由 server.py 托管。
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5179,
    strictPort: false,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8771',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    chunkSizeWarningLimit: 1400,
  },
})
