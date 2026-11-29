import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  testDir: './integration',
  testMatch: '**/release-image-security.spec.ts',
  outputDir: './e2e-results/release-image-security',
  reporter: 'list',
  use: {
    ...devices['Pixel 5'],
    headless: true,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
})
