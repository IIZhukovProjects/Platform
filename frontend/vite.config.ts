import { defineConfig, type ProxyOptions } from 'vite'
import react from '@vitejs/plugin-react'
import { Agent as HttpAgent } from 'node:http'
import { Agent as HttpsAgent } from 'node:https'
import { isIP, type LookupFunction } from 'node:net'

// The opt-in real preview runs on a separate localhost origin, keeping its
// host-only session cookies separate from the mock at 127.0.0.1.
const realPreview = process.env.PLATFORM_REAL_API === '1'
const realOrigin = 'https://platform.iizhukov.ru'
const localOrigin = 'http://localhost:5193'
const target = realPreview
  ? realOrigin
  : (process.env.VITE_API_PROXY_TARGET ?? 'http://127.0.0.1:8000')
// Optional development routing override; hostname, SNI and TLS verification stay intact.
const apiAddress = process.env.PLATFORM_REAL_API_ADDRESS
if (apiAddress && !isIP(apiAddress)) throw new Error('PLATFORM_REAL_API_ADDRESS must be an IP')
const lookup: LookupFunction | undefined =
  realPreview && apiAddress
    ? (_host, options, callback) =>
        callback(
          null,
          options.all ? [{ address: apiAddress, family: isIP(apiAddress) }] : apiAddress,
          isIP(apiAddress),
        )
    : undefined
const agent = target.startsWith('https:')
  ? new HttpsAgent({ keepAlive: true, maxSockets: 8, maxFreeSockets: 4, lookup })
  : new HttpAgent({ keepAlive: true, maxSockets: 8, maxFreeSockets: 4, lookup })
const apiProxy: ProxyOptions = {
  target,
  agent,
  ws: true,
  ...(realPreview
    ? ({
        changeOrigin: true,
        secure: true,
        cookieDomainRewrite: '',
        configure(proxy) {
          // Preserve the production API's CSRF/WS Origin checks for this explicit,
          // loopback-only preview. Origins from other sites are never rewritten.
          const forwardOrigin = (
            upstream: { setHeader(name: string, value: string): void },
            request: { headers: { origin?: string } },
          ) => {
            if (request.headers.origin === localOrigin) upstream.setHeader('Origin', realOrigin)
          }
          proxy.on('proxyReq', forwardOrigin)
          proxy.on('proxyReqWs', forwardOrigin)
        },
      } satisfies Partial<ProxyOptions>)
    : {}),
}
export default defineConfig({
  plugins: [react()],
  server: { proxy: { '/api': apiProxy } },
  preview: { host: '127.0.0.1', proxy: { '/api': apiProxy } },
})
