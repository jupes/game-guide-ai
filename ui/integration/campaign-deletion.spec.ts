import { expect, test } from '@playwright/test'

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing local campaign fixture ${name}`)
  return value
}

test('deleting a campaign in the GM workspace revokes an open player table and shared screen', async ({ browser, context, page }, info) => {
  const write = fixture('PLAYER_URL')
  const read = fixture('SCREEN_URL')
  const campaign = fixture('DELETE_CAMPAIGN')
  const path = `/campaigns/${campaign}/delete`
  await context.addCookies([{ name: 'gga_session', value: fixture('OTHER_GM_COOKIE'), url: write + '/' }])
  const created = await context.request.post(write + '/conversations', {
    headers: { Origin: write }, data: { schema_version: 1, campaign_id: campaign, started_mode: 'gm' },
  })
  expect(created.status()).toBe(201)
  const { conversation_id: thread } = await created.json() as { conversation_id: string }

  const playerBrowser = await browser.browserType().launch()
  const displayBrowser = await browser.browserType().launch()
  try {
    const player = await playerBrowser.newPage({ viewport: { width: 390, height: 780 } })
    const display = await displayBrowser.newPage()
    await player.context().addCookies([{ name: 'gga_session', value: fixture('DELETE_PLAYER'), url: read + '/' }])
    await display.context().addCookies([{ name: 'gga_screen', value: fixture('DELETE_SCREEN'),
      domain: new URL(read).hostname, path: '/table', httpOnly: true, sameSite: 'Strict' }])
    for (const viewer of [player, display]) {
      await viewer.goto(`${read}/table?campaign_id=${campaign}`)
      await expect(viewer.locator('#table-projections')).toContainText('Vashti')
    }

    await page.goto(`${write}/workspace#campaign=${campaign}&conversation=${thread}`)
    await page.getByRole('button', { name: 'Open navigation' }).click()
    await page.getByRole('button', { name: 'Delete campaign', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'Delete Lantern Crossing?' })
    await expect(dialog).toBeVisible()
    await expect(dialog.getByLabel('Your password')).toBeVisible()
    await page.screenshot({ path: info.outputPath('campaign-delete-confirmation.png'), animations: 'disabled', scale: 'css' })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await dialog.getByLabel('Your password').fill(fixture('DELETE_PASSWORD'))
    const response = page.waitForResponse(r => r.request().method() === 'POST' && new URL(r.url()).pathname === path)
    await dialog.getByRole('button', { name: 'Delete', exact: true }).click()
    expect((await response).status()).toBe(204)
    const heading = page.getByRole('heading', { level: 1, name: 'Your Campaigns' })
    await expect(heading).toBeVisible()
    await expect(page.getByRole('group', { name: 'Lantern Crossing' })).toHaveCount(0)
    for (const viewer of [player, display]) {
      await expect(viewer.locator('#table-projections')).toBeEmpty()
      await expect(viewer.locator('#table-status')).toHaveText('This table is unavailable.')
    }
    await player.screenshot({ path: info.outputPath('campaign-deleted-player.png'), animations: 'disabled', scale: 'css' })

    expect((await context.request.get(`${read}/conversations/${thread}`)).status()).toBe(404)
    expect((await context.request.get(`${read}/campaigns/${campaign}`)).status()).toBe(404)
    expect((await context.request.post(read + path, { headers: { Origin: read },
      data: { schema_version: 1, password: fixture('DELETE_PASSWORD') } })).status()).toBe(204)
    await page.reload()
    await expect(heading).toBeVisible()
    await expect(page.getByRole('group', { name: 'Lantern Crossing' })).toHaveCount(0)
  } finally {
    await Promise.all([playerBrowser.close(), displayBrowser.close()])
  }
})
