import { expect, test, type BrowserContext } from '@playwright/test'

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing conversation deletion fixture ${name}`)
  return value
}

async function createConversation(context: BrowserContext, origin: string, title: string, campaign?: string) {
  const response = await context.request.post(origin + '/conversations', {
    headers: { Origin: origin },
    data: { schema_version: 1, title, started_mode: campaign ? 'gm' : 'sage', campaign_id: campaign },
  })
  expect(response.status()).toBe(201)
  return (await response.json() as { conversation_id: string }).conversation_id
}

test('phone navigation keeps a personal conversation after a failed delete and removes both copies on retry',
  async ({ context, page }, info) => {
    const write = fixture('PLAYER_URL')
    const read = fixture('SCREEN_URL')
    const title = 'Ferry crossing notes'
    const indexedTitle = 'Lighthouse notes'
    await context.addCookies([{ name: 'gga_session', value: fixture('PEER_OWNER_COOKIE'), url: write + '/' }])
    const id = await createConversation(context, write, title)
    const indexedId = await createConversation(context, write, indexedTitle)
    const path = `/conversations/${id}`
    await page.setViewportSize({ width: 320, height: 680 })
    await page.addInitScript(({ id, title }) => {
      const key = 'game-guide-ai:conversations'
      if (!sessionStorage.getItem('deletion-fixture-installed')) {
        localStorage.setItem(key, JSON.stringify([{ id, title, mode: 'sage', createdAt: '2026-01-01T00:00:00Z' }]))
        sessionStorage.setItem('deletion-fixture-installed', '1')
      }
    }, { id, title })
    const localIds = () => page.evaluate(() =>
      Object.keys(localStorage).filter(key => key.startsWith('game-guide-ai:conversations'))
        .flatMap(key => JSON.parse(localStorage.getItem(key) ?? '[]').map((row: { id: string }) => row.id)))

    await page.goto(write + '/')
    await page.getByRole('button', { name: 'Sage', exact: true }).click()
    const menu = page.getByRole('button', { name: 'Open navigation' })
    await menu.click()
    const nav = page.getByRole('dialog', { name: 'Navigation', exact: true })
    const row = nav.getByRole('button', { name: title, exact: true })
    await row.click()
    await menu.click()
    await expect(row).toHaveAttribute('aria-pressed', 'true')
    expect(await localIds()).toContain(id)

    const opener = nav.getByRole('button', { name: `Delete ${title}`, exact: true })
    const dialog = page.getByRole('dialog', { name: 'Delete conversation', exact: true })
    const submit = dialog.getByRole('button', { name: 'Delete conversation', exact: true })
    const target = await opener.boundingBox()
    expect(target?.width).toBeGreaterThanOrEqual(44)
    expect(target?.height).toBeGreaterThanOrEqual(44)
    await opener.click()
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeFocused()
    await expect(dialog).toContainText(title)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.screenshot({ path: info.outputPath('conversation-delete-confirmation.png'), animations: 'disabled', scale: 'css' })
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await expect(opener).toBeFocused()

    await page.route(write + path, async route => {
      if (route.request().method() === 'DELETE') await route.fulfill({ status: 503 })
      else await route.fallback()
    })
    await opener.click()
    await submit.click()
    await expect(dialog.getByRole('alert')).toHaveText('Couldn’t confirm deletion. You can retry.')
    await expect(page.locator('.left-nav__conversation').filter({ hasText: title })).toHaveCount(1)
    expect(await localIds()).toContain(id)
    expect((await context.request.get(read + path)).status()).toBe(200)
    await page.screenshot({ path: info.outputPath('conversation-delete-retry.png'), animations: 'disabled', scale: 'css' })

    await page.unroute(write + path)
    const deletion = page.waitForResponse(response => response.url() === write + path && response.request().method() === 'DELETE')
    await dialog.getByRole('button', { name: 'Retry', exact: true }).click()
    expect((await deletion).status()).toBe(204)
    await expect(dialog).toHaveCount(0)
    await expect(row).toHaveCount(0)
    await expect(nav.getByRole('button', { name: 'Close navigation' })).toBeFocused()
    expect(await localIds()).not.toContain(id)
    expect((await context.request.get(read + path)).status()).toBe(404)
    expect((await context.request.get(`${read}/conversations/${indexedId}`)).status()).toBe(200)

    // This row has no local copy and must be removed from the server index cache.
    await nav.getByRole('button', { name: `Delete ${indexedTitle}`, exact: true }).click()
    await submit.click()
    await expect(dialog).toHaveCount(0)
    await expect(nav.getByRole('button', { name: indexedTitle, exact: true })).toHaveCount(0)
    expect((await context.request.get(`${read}/conversations/${indexedId}`)).status()).toBe(404)
    await nav.getByRole('button', { name: 'Spell', exact: true }).click()
    await menu.click()
    await nav.getByRole('button', { name: 'Sage', exact: true }).click()
    await menu.click()
    await expect(row).toHaveCount(0)
    await page.goto(write + '/')
    await page.getByRole('button', { name: 'Sage', exact: true }).click()
    await menu.click()
    await expect(row).toHaveCount(0)
    await expect(nav.getByRole('button', { name: indexedTitle, exact: true })).toHaveCount(0)
  })

test('deleting an open GM conversation clears the selected thread while keeping its campaign',
  async ({ context, page }) => {
    const write = fixture('PLAYER_URL')
    const read = fixture('SCREEN_URL')
    const campaign = fixture('PEER_CAMPAIGN')
    const title = 'Retired lookout thread'
    await context.addCookies([{ name: 'gga_session', value: fixture('PEER_OWNER_COOKIE'), url: write + '/' }])
    const thread = await createConversation(context, write, title, campaign)
    await page.setViewportSize({ width: 320, height: 680 })
    await page.goto(`${write}/workspace#campaign=${campaign}&conversation=${thread}`)
    const menu = page.getByRole('button', { name: 'Open navigation' })
    await menu.click()
    const nav = page.getByRole('dialog', { name: 'Navigation', exact: true })
    const row = nav.getByRole('button', { name: title, exact: true })
    await expect(row).toHaveAttribute('aria-pressed', 'true')
    await nav.getByRole('button', { name: `Delete ${title}`, exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'Delete conversation', exact: true })
    await dialog.getByRole('button', { name: 'Delete conversation', exact: true }).click()
    await expect(dialog).toHaveCount(0)
    await expect(row).toHaveCount(0)
    await expect(page).toHaveURL(`${write}/workspace#campaign=${campaign}`)
    expect((await context.request.get(`${read}/conversations/${thread}`)).status()).toBe(404)
    expect((await context.request.get(`${read}/campaigns/${campaign}`)).status()).toBe(200)
    await nav.getByRole('button', { name: 'Sage', exact: true }).click()
    await menu.click()
    await nav.getByRole('button', { name: 'GM', exact: true }).click()
    await expect(page).toHaveURL(`${write}/workspace#campaign=${campaign}`)
    await menu.click()
    await expect(row).toHaveCount(0)
  })

test('a player can delete a local draft once its first send settles', async ({ context, page }) => {
  const origin = fixture('PLAYER_URL')
  await context.addCookies([{ name: 'gga_session', value: fixture('PLAYER_COOKIE'), url: origin + '/' }])
  await page.setViewportSize({ width: 320, height: 680 })
  await page.goto(origin + '/')
  await page.getByRole('button', { name: 'Sage', exact: true }).click()
  const menu = page.getByRole('button', { name: 'Open navigation' })
  const nav = page.getByRole('dialog', { name: 'Navigation', exact: true })
  await menu.click()
  await nav.getByRole('button', { name: 'New conversation', exact: true }).click()

  const title = 'Notes for the crossing'
  let finish!: () => void
  const reply = new Promise<void>(resolve => { finish = resolve })
  await page.route(origin + '/chat', async route => {
    await reply
    await route.fulfill({ status: 503 })
  })
  try {
    await page.getByPlaceholder('Ask…').fill(title)
    const sent = page.waitForRequest(request => request.url() === origin + '/chat' && request.method() === 'POST')
    await page.getByRole('button', { name: 'Send message', exact: true }).click()
    const { conversation_id: id } = (await sent).postDataJSON() as { conversation_id: string }
    expect(id).toBeTruthy()
    await menu.click()
    await nav.getByRole('button', { name: `Delete ${title}`, exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'Delete conversation', exact: true })
    const submit = dialog.getByRole('button', { name: 'Delete conversation', exact: true })
    await expect(dialog.getByRole('status')).toHaveText('Wait for the current reply before deleting.')
    await expect(submit).toBeDisabled()
    finish()
    await expect(submit).toBeEnabled()
    const deletion = page.waitForResponse(response => response.url() === `${origin}/conversations/${id}` &&
      response.request().method() === 'DELETE')
    await submit.click()
    expect((await deletion).status()).toBe(204)
    await expect(nav.getByRole('button', { name: title, exact: true })).toHaveCount(0)
  } finally {
    finish()
  }
})
