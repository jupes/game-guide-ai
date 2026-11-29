import { defineConfig, devices } from '@playwright/test'

// Each run starts a fresh live-table fixture. The test ends that table.
const webkit = process.env.TABLE_BROWSER_ENGINE === 'webkit'
const wideShare = '**/wide-share-chat.spec.ts'
const releaseImage = '**/release-image-security.spec.ts'

export default defineConfig({
  testDir: './integration',
  outputDir: `./e2e-results/table-stream-${webkit ? 'webkit' : 'chromium'}`,
  reporter: 'list',
  workers: 1,
  projects: webkit
    ? [
      { name: 'table-stream-webkit', testIgnore: [wideShare, releaseImage], use: devices['iPhone 13'] },
      { name: 'workbench-wide-webkit', testMatch: wideShare, use: devices['Desktop Safari'] },
    ]
    : [
      { name: 'table-stream-chromium', testIgnore: [wideShare, releaseImage], use: devices['Pixel 5'] },
      { name: 'workbench-media-desktop', testMatch: ['**/workbench-media.spec.ts', wideShare], use: devices['Desktop Chrome'] },
    ],
  use: {
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
})
