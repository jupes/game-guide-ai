import { promises as fs } from 'node:fs'
import path from 'node:path'
import { expect, test } from '@playwright/test'
import { createServer } from 'vite'
import { declaredDefaultHeader } from './securityHeaders'

test('Vite serves the default device policy on each app document', async ({ page }) => {
  const conf = await fs.readFile(path.resolve('nginx.conf'), 'utf-8')
  const expected = declaredDefaultHeader(conf, 'Permissions-Policy')
  const server = await createServer({
    configFile: path.resolve('vite.config.ts'),
    logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0, open: false, strictPort: true },
  })
  try {
    await server.listen()
    const address = server.httpServer?.address()
    if (!address || typeof address === 'string') throw new Error('Vite did not bind a local TCP address')
    const origin = `http://127.0.0.1:${address.port}`
    // Inspect entry-point document responses without contacting the app's configured dev API.
    await page.route(`${origin}/**`, route => route.request().isNavigationRequest() ? route.continue() : route.abort())
    for (const entry of ['/', '/workspace', '/table']) {
      const response = await page.goto(origin + entry)
      expect(response?.status(), entry).toBe(200)
      expect(response?.headers()['content-type'], entry).toContain('text/html')
      expect(response?.headers()['permissions-policy'], entry).toBe(expected)
    }
  } finally {
    await server.close()
  }
})
