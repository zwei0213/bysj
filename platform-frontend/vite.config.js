import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const backendTarget = process.env.VITE_BACKEND_ORIGIN || 'http://127.0.0.1:8000'
const sharedProxy = {
  '/api': {
    target: backendTarget,
    changeOrigin: true,
    timeout: 300000,
    proxyTimeout: 300000,
  },
  '/internal': {
    target: backendTarget,
    changeOrigin: true,
    timeout: 300000,
    proxyTimeout: 300000,
  },
  '/media': {
    target: backendTarget,
    changeOrigin: true,
    timeout: 300000,
    proxyTimeout: 300000,
  },
}

export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    allowedHosts: true,
    proxy: sharedProxy,
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
    allowedHosts: true,
    proxy: sharedProxy,
  },
})
