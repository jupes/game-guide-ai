import { expect, test } from '@playwright/test'

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing table browser fixture ${name}`)
  return value
}

test('reloading an active GM workspace opens a fresh stream without a page error', async ({ page }) => {
  const origin = fixture('PLAYER_URL'), campaign = fixture('MEDIA_CAMPAIGN')
  const thread = fixture('HISTORY_THREAD'), documentId = fixture('MEDIA_PUBLIC_DOCUMENT')
  await page.context().addCookies([{ name: 'gga_session', value: fixture('MEDIA_OWNER_COOKIE'), url: origin + '/' }])
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  const opening = () => page.waitForResponse(response =>
    response.url() === `${origin}/campaigns/${campaign}/stream` && response.ok())
  const firstStream = opening()
  await page.goto(`${origin}/workspace#campaign=${campaign}&conversation=${thread}&document=${documentId}`)
  await firstStream
  const document = page.getByRole('heading', { name: 'Vashti', exact: true })
  await expect(document).toBeVisible()
  const nextStream = opening()
  await page.reload()
  await nextStream
  await expect(document).toBeVisible()
  expect(errors).toEqual([])
})

for (const pane of ['Chat', 'Canvas'] as const) {
  test(`a reader keeps the same turn when earlier history finishes in ${pane}`, async ({ page }) => {
    const origin = fixture('PLAYER_URL'), campaign = fixture('MEDIA_CAMPAIGN')
    const thread = fixture('HISTORY_THREAD'), documentId = fixture('MEDIA_PUBLIC_DOCUMENT')
    await page.context().addCookies([{ name: 'gga_session', value: fixture('MEDIA_OWNER_COOKIE'), url: origin + '/' }])
    await page.setViewportSize({ width: 667, height: 375 })
    await page.goto(`${origin}/workspace#campaign=${campaign}&conversation=${thread}&document=${documentId}`)
    await expect(page.getByRole('heading', { name: 'Vashti', exact: true })).toBeVisible()
    const chat = page.getByRole('button', { name: 'Chat', exact: true })
    await chat.tap()

    const feed = page.getByRole('region', { name: 'Conversation' })
    const firstTurn = page.getByText('Harbour log turn 4', { exact: true })
    await expect(firstTurn).toBeAttached()
    await feed.focus()
    await page.keyboard.press('Home')
    await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBe(0)
    const position = () => firstTurn.evaluate(el =>
      el.getBoundingClientRect().top - el.closest('[role="region"]')!.getBoundingClientRect().top)
    let before = await position()

    // Hold the real cursor response after the service has read it. Opening
    // Canvas conceals the mounted feed and gives it zero layout dimensions.
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    let fetched = false
    await page.route(`**/conversations/${thread}/timeline?cursor=*`, async route => {
      const response = await route.fetch()
      fetched = response.ok()
      await gate
      await route.fulfill({ response })
    })
    try {
      await feed.getByRole('button', { name: 'Load earlier' }).tap()
      await expect.poll(() => fetched).toBe(true)
      if (pane === 'Canvas') {
        await page.getByRole('button', { name: 'Canvas', exact: true }).tap()
        await expect(feed).toBeHidden()
      } else {
        // Keep reading while the network is slow. Record the reader's chosen
        // position after the native PageDown animation has finished.
        await feed.focus()
        const scrolled = feed.evaluate(el => new Promise<number>(resolve => {
          el.addEventListener('scrollend', () => resolve(el.scrollTop), { once: true })
        }))
        await page.keyboard.press('PageDown')
        expect(await scrolled).toBeGreaterThan(0)
        before = await position()
      }
      release()
      await expect(page.getByText('Harbour log turn 0', { exact: true })).toBeAttached()
      if (pane === 'Canvas') {
        await page.setViewportSize({ width: 390, height: 844 })
        await chat.tap()
      }
      await expect(feed).toBeVisible()
      await expect.poll(async () => Math.abs(await position() - before)).toBeLessThan(2)
      await expect(page.getByRole('button', { name: 'Jump to latest' })).toBeVisible()
    } finally {
      release()
    }
  })
}
