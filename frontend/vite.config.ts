import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv, type ProxyOptions } from 'vite'

// The browser only ever talks to this server, which forwards /api to the
// routing backend. A phone on the LAN therefore never needs the backend's address.
function apiProxy(target: string): Record<string, ProxyOptions> {
  return {
    '/api': {
      target,
      changeOrigin: true,
      configure(proxy) {
        proxy.on('error', (_error, _request, response) => {
          if (!('writeHead' in response) || response.headersSent) return
          response.writeHead(502, { 'content-type': 'application/json' })
          response.end(JSON.stringify({ detail: { code: 'backend_unreachable', message: 'The routing server is not running.' } }))
        })
      },
    },
  }
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, 'FOGROUTE_')
  const proxy = apiProxy(env.FOGROUTE_API_URL || 'http://127.0.0.1:8000')
  return {
    plugins: [react()],
    server: { proxy },
    preview: { proxy },
    worker: { format: 'es' },
  }
})
