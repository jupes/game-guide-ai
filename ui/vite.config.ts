/// <reference types="vitest/config" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// https://vite.dev/config/
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { storybookTest } from '@storybook/addon-vitest/vitest-plugin';
import { playwright } from '@vitest/browser-playwright';
const dirname = typeof __dirname !== 'undefined' ? __dirname : path.dirname(fileURLToPath(import.meta.url));

// More info at: https://storybook.js.org/docs/next/writing-tests/integrations/vitest-addon
export default defineConfig({
  plugins: [react(), {
    name: 'player-table-entry',
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const [path, query] = (request.url ?? '').split(/\?(.*)/s, 2)
        if (path === '/table.html') {
          response.writeHead(404).end()
          return
        }
        if (path === '/table') request.url = query === undefined ? '/table.html' : `/table.html?${query}`
        next()
      })
    },
  }],
  build: {
    rolldownOptions: {
      input: { app: path.resolve(dirname, 'index.html'), table: path.resolve(dirname, 'table.html') },
    },
  },
  server: {
    // Match the production device policy on HTML served by the dev process.
    headers: { 'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=()' },
    // Dev wiring: same-origin in the browser, no CORS changes to the service.
    // Keep in sync with nginx.conf (the compose-mode proxy) — every service
    // API prefix must appear in BOTH, or the SPA fallback swallows it (cnqf).
    proxy: {
      '/chat': 'http://localhost:8000',
      '/healthz': 'http://localhost:8000',
      '^/health/ready(?:\\?|$)': 'http://localhost:8000',
      '/conversations': 'http://localhost:8000',
      '/metrics': 'http://localhost:8000',
      '/auth': 'http://localhost:8000',
      '/models': 'http://localhost:8000',
      '/campaigns': 'http://localhost:8000',
      '/seats': 'http://localhost:8000',
      '^/table/screen(?:\\?|$)': 'http://localhost:8000',
      '^/table/leave(?:\\?|$)': 'http://localhost:8000',
      '^/table/identity(?:\\?|$)': 'http://localhost:8000',
      '^/table/sign-out(?:\\?|$)': 'http://localhost:8000',
      '^/table/snapshot(?:\\?|$)': 'http://localhost:8000',
      '^/table/stream(?:\\?|$)': 'http://localhost:8000',
      '^/table/presence(?:\\?|$)': 'http://localhost:8000',
      '^/table/assets/': 'http://localhost:8000',
    }
  },
  test: {
    // Measured over the jsdom project only: the storybook project renders every
    // story in a real browser, which inflates the number without adding any
    // assertions about behaviour.
    coverage: {
      provider: 'v8',
      include: ['src/**/*.{ts,tsx}'],
      exclude: [
        'src/**/*.{test,spec}.{ts,tsx}',
        'src/**/*.stories.tsx',
        'src/test-setup.ts',
        'src/main.tsx',        // the mount point; nothing to assert
        'src/vite-env.d.ts',
      ],
      reporter: ['text-summary', 'lcov'],
      // A RATCHET set just under the value measured when the gate went in, not a
      // target. Raise it when the number rises; never lower it to make a build
      // pass. Statements/lines rather than branches, since the branch number is
      // dominated by defensive `??` chains in the API client.
      thresholds: {
        statements: 85,   // measured 87.76 when introduced
        lines: 88,        // measured 90.62
        functions: 87,    // measured 89.62
        branches: 80,     // measured 83.16
      },
    },
    projects: [{
      extends: true,
      test: {
        name: 'jsdom',
        environment: 'jsdom',
        globals: true,
        // `scripts/**` covers hangGuard.test.ts (agent-forge-harness-w1e): a
        // plain Node module, not app source, but it still wants jsdom's
        // environment/globals and no real browser.
        include: ['src/**/*.{test,spec}.{ts,tsx}', 'scripts/**/*.{test,spec}.ts'],
        setupFiles: './src/test-setup.ts'
      }
    }, {
      extends: true,
      plugins: [
      // The plugin will run tests for the stories defined in your Storybook config
      // See options at: https://storybook.js.org/docs/next/writing-tests/integrations/vitest-addon#storybooktest
      storybookTest({
        configDir: path.join(dirname, '.storybook')
      })],
      test: {
        name: 'storybook',
        browser: {
          enabled: true,
          headless: true,
          provider: playwright({}),
          instances: [{
            browser: 'chromium'
          }]
        }
      }
    }]
  }
});
