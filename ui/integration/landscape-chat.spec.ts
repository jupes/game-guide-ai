import { randomBytes } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test'
import { TableSessionAnswerSchema, TableSnapshotSchema } from '../src/gm/contracts'

function fixture(name: string) {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing table browser fixture ${name}`)
  return value
}

async function prepareThread(request: APIRequestContext, origin: string, campaign: string, alt = 'Floor plan of the Tidepool Archive') {
  const headers = { Origin: origin }
  const base = `${origin}/campaigns/${campaign}`
  const post = async (path: string, data: object) => {
    const result = await request.post(path, { headers, data: { schema_version: 1, ...data } })
    expect(result.ok(), await result.text()).toBe(true)
    return result.json()
  }
  const { conversation_id } = await post(origin + '/conversations', { campaign_id: campaign, started_mode: 'gm' })
  const image = readFileSync(fileURLToPath(new URL('./fixtures/tidepool-archive.png', import.meta.url)))
  const { asset_id } = await post(base + '/assets/attachment-intents', {
    campaign_id: campaign, command_id: randomBytes(16).toString('base64url'), kind: 'image',
    media_type: 'image/png', size_bytes: image.length, alt,
  })
  const asset = `${base}/assets/${asset_id}`
  const upload = await request.put(asset + '/bytes', { headers: { ...headers, 'Content-Type': 'image/png' }, data: image })
  expect(upload.status()).toBe(200)
  for (const use of ['map', 'portrait']) await post(asset + '/attach', { conversation_id, use })
  return { conversationId: conversation_id as string, statusUrl: asset + '/status' }
}

async function shareDocument(request: APIRequestContext, origin: string, campaign: string, documentId: string) {
  const base = `${origin}/campaigns/${campaign}`
  const current = await request.get(base + '/table-session')
  const { session } = TableSessionAnswerSchema.parse(await current.json())
  if (session?.state !== 'live') throw new Error('Expected the media fixture to have a live table')
  const shared = await request.post(base + '/reveals', {
    headers: { Origin: origin },
    data: {
      schema_version: 1, command_id: randomBytes(16).toString('base64url'), document_id: documentId,
      session_id: session.session_id, reveal_epoch: session.reveal_epoch, version: 1, mask: ['name'], audience: { kind: 'table' },
    },
  })
  expect(shared.status(), await shared.text()).toBe(200)
}

function touchPoint(control: Locator, whole = false) {
  return control.evaluate((el, full) => {
    const rect = el.getBoundingClientRect()
    const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2
    const points = full ? [[x,y],[rect.left + 8,y],[rect.right - 8,y],[x,rect.top + 8],[x,rect.bottom - 8]] : [[x,y]]
    return rect.height >= 44 && rect.width >= 44 && points.every(([px,py]) => el.contains(document.elementFromPoint(px,py)))
      ? { x, y } : null
  }, whole)
}

async function tap(page: Page, control: Locator, whole = false) {
  await expect.poll(() => touchPoint(control, whole)).not.toBeNull()
  const point = (await touchPoint(control, whole))!
  await page.touchscreen.tap(point.x, point.y)
}

async function openChat(page: Page, width: number, height: number) {
  const origin = fixture('PLAYER_URL'), campaign = fixture('MEDIA_CAMPAIGN'), documentId = fixture('MEDIA_PUBLIC_DOCUMENT')
  await page.context().addCookies([{ name: 'gga_session', value: fixture('MEDIA_OWNER_COOKIE'), url: origin + '/' }])
  const { conversationId } = await prepareThread(page.request, origin, campaign)
  await shareDocument(page.request, origin, campaign, documentId)
  await page.setViewportSize({ width, height })
  await page.goto(`${origin}/workspace#campaign=${campaign}&conversation=${conversationId}&document=${documentId}`)
  await expect(page.getByRole('heading', { name: 'Vashti', exact: true })).toBeVisible()
  const stop = page.locator('.app-header .reveal-indicator').getByRole('button', { name: /^Stop all(?: \(\d+\))?$/ })
  await expect(stop).toBeVisible()
  await expect(page.locator('.app-header .reveal-indicator').getByRole('button', { name: '1 live' })).toBeVisible()
  await page.getByRole('button', { name: 'Chat', exact: true }).tap()
  const feed = page.getByRole('region', { name: 'Conversation' })
  await expect(feed.getByRole('button', { name: 'Expand image' })).toHaveCount(2)
  return { origin, campaign, feed, stop }
}

async function reachOlderAction(page: Page, feed: Locator, action: Locator, chromium: boolean) {
  const start = await feed.evaluate(el => el.scrollTop)
  expect(start).toBeGreaterThan(0)
  await feed.focus()
  const finger = chromium ? await page.context().newCDPSession(page) : null
  try {
    for (let step = 0; step < 22 && !await touchPoint(action); step++) {
      const view = (await feed.boundingBox())!
      const target = (await action.boundingBox())!
      const distance = target.y + target.height / 2 - (view.y + view.height / 2)
      const before = await feed.evaluate(el => el.scrollTop)
      if (finger) {
        const x = view.x + view.width * 0.24
        const y = view.y + view.height * (distance < 0 ? 0.18 : 0.82)
        const length = Math.sign(-distance) * Math.min(Math.abs(distance), view.height * 0.64)
        await finger.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] })
        for (let i = 1; i <= 8; i++) {
          await finger.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: y + length * i / 8 }] })
          await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => resolve())))
        }
        await finger.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      } else {
        // Mobile WebKit exposes native keyboard scrolling and taps through Playwright.
        await page.keyboard.press(distance < 0 ? 'ArrowUp' : 'ArrowDown')
      }
      await expect.poll(() => feed.evaluate(el => el.scrollTop)).not.toBe(before)
    }
  } finally {
    await finger?.detach()
  }
  expect(await feed.evaluate(el => el.scrollTop)).toBeLessThan(start)
  await expect.poll(() => touchPoint(action)).not.toBeNull()
}

for (const viewport of [{ width: 667, height: 375 }, { width: 844, height: 390 }]) {
  test(`a GM can read earlier turns, compose and stop a live table at ${viewport.width}px`,
    async ({ context, page, browserName }, info) => {
      const { origin, campaign, feed, stop } = await openChat(page, viewport.width, viewport.height)
      const chat = page.getByRole('button', { name: 'Chat', exact: true })
      const canvas = page.getByRole('button', { name: 'Canvas', exact: true })
      await page.screenshot({ path: info.outputPath(`landscape-${viewport.width}-chat.png`), scale: 'css', animations: 'disabled' })
      // Enough room for a legible line and a complete 44px action.
      await expect.poll(() => feed.evaluate(el => el.clientHeight)).toBeGreaterThanOrEqual(72)
      const message = page.getByRole('textbox', { name: 'Message', exact: true })
      const send = page.getByRole('button', { name: 'Send message', exact: true })
      const draft = 'Ask the archive keeper which stair leads to the tide pools.'
      if (viewport.width === 667) {
        await tap(page, page.getByRole('button', { name: 'More', exact: true }))
        const menu = page.getByRole('menu', { name: 'More tools' })
        await expect.poll(() => touchPoint(menu.getByRole('menuitem').first())).not.toBeNull()
        await page.keyboard.press('Escape')
        await expect(menu).toBeHidden()
        await tap(page, message)
        await page.keyboard.insertText('/')
        const tools = page.getByRole('listbox', { name: 'Tools' })
        await expect.poll(() => touchPoint(tools.getByRole('option').first())).not.toBeNull()
        await expect(message).toBeFocused()
        await page.keyboard.press('Escape')
        await expect(tools).toBeHidden()
        await message.fill('')
      }
      await tap(page, message)
      await page.keyboard.insertText(draft)
      for (const control of [chat, canvas, stop, send]) await expect.poll(() => touchPoint(control, true)).not.toBeNull()
      await tap(page, canvas)
      await expect(page.getByRole('heading', { name: 'Vashti', exact: true })).toBeVisible()
      await tap(page, chat)
      await expect(message).toHaveValue(draft)

      const older = feed.locator('.thread-image').filter({ has: page.getByText('Map', { exact: true }) })
      const action = older.getByRole('button', { name: 'Link to document', exact: true })
      await reachOlderAction(page, feed, action, browserName === 'chromium')
      await page.screenshot({ path: info.outputPath(`landscape-${viewport.width}-earlier.png`), scale: 'css', animations: 'disabled' })
      await tap(page, action)
      const dialog = page.getByRole('dialog', { name: 'Map', exact: true })
      await expect(dialog.getByRole('combobox', { name: 'Document', exact: true })).toBeVisible()
      await page.keyboard.press('Escape')
      await expect(action).toBeFocused()

      const share = page.getByRole('button', { name: 'Share table', exact: true })
      const end = page.getByRole('button', { name: 'End session', exact: true })
      await expect.poll(() => touchPoint(end, true)).not.toBeNull()
      await tap(page, share, true)
      await expect(page.getByRole('textbox', { name: 'Table address' })).toHaveValue(
        `${origin}/table?campaign_id=${campaign}`)
      if (viewport.width === 667) {
        const session = page.locator('.workspace-shell__session')
        await expect(session.getByRole('switch', { name: 'Table audio' })).toBeChecked()
        await session.getByRole('button', { name: 'Show QR code' }).tap()
        const qr = session.getByRole('img', { name: 'QR code for the player table' })
        await expect(qr).toBeVisible()
        await session.evaluate(el => { el.scrollTop = el.scrollHeight })
        await expect.poll(() => qr.evaluate(el => {
          const { left, top, right, bottom } = el.getBoundingClientRect()
          return [left + 1, right - 1].every(x => [top + 1, bottom - 1].every(y =>
            el.contains(document.elementFromPoint(x, y))))
        })).toBe(true)
      }
      await tap(page, share)
      await expect(message).toHaveValue(draft)
      const stopped = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/reveals/stop'))
      await tap(page, stop)
      expect((await stopped).status()).toBe(200)
      const snapshot = await context.request.get(`${fixture('SCREEN_URL')}/table/snapshot?campaign_id=${campaign}`)
      expect(snapshot.status()).toBe(200)
      const frame = TableSnapshotSchema.parse(await snapshot.json()).frames.find(item => item.event === 'snapshot')
      expect(frame?.slots).toEqual([expect.objectContaining({ slot: 'table', content: null })])
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    })
}

test('a GM can read, compose, share the address and stop on a compact portrait phone', async ({ page }, info) => {
  const { feed, stop } = await openChat(page, 320, 568)
  await page.screenshot({ path: info.outputPath('portrait-320-chat.png'), scale: 'css', animations: 'disabled' })
  await expect.poll(() => feed.evaluate(el => el.clientHeight)).toBeGreaterThanOrEqual(72)
  const message = page.getByRole('textbox', { name: 'Message', exact: true })
  await tap(page, message)
  await page.keyboard.insertText('Meet at the lower stair.')
  await expect.poll(() => touchPoint(page.getByRole('button', { name: 'Send message' }), true)).not.toBeNull()
  const share = page.getByRole('button', { name: 'Share table', exact: true })
  await tap(page, share, true)
  await expect(page.getByRole('textbox', { name: 'Table address' })).toBeVisible()
  await tap(page, share)
  await expect(message).toHaveValue('Meet at the lower stair.')
  const stopped = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/reveals/stop'))
  await tap(page, stop, true)
  expect((await stopped).status()).toBe(200)
})

test('a one-pixel portrait resize keeps live controls and the GM conversation usable', async ({ page }) => {
  const { feed, stop } = await openChat(page, 320, 700)
  const message = page.getByRole('textbox', { name: 'Message', exact: true })
  const draft = 'Leave the lower stair open.'
  await message.fill(draft)
  await expect(message).toBeFocused()
  const before = await feed.evaluate(el => el.clientHeight)

  await page.setViewportSize({ width: 320, height: 701 })
  await expect.poll(() => feed.evaluate(el => el.clientHeight)).toBeGreaterThanOrEqual(before)
  await expect(message).toHaveValue(draft)
  await expect(message).toBeFocused()
  await expect.poll(() => touchPoint(stop, true)).not.toBeNull()

  await page.setViewportSize({ width: 375, height: 812 })
  await expect.poll(() => feed.evaluate(el => el.clientHeight)).toBeGreaterThanOrEqual(180)
  const share = page.getByRole('button', { name: 'Share table', exact: true })
  const end = page.getByRole('button', { name: 'End session', exact: true })
  const audio = page.locator('.session-control__audio label')
  for (const control of [share, end, audio]) {
    await expect.poll(() => touchPoint(control, true)).not.toBeNull()
  }
  await tap(page, share, true)
  await expect(page.getByRole('textbox', { name: 'Table address' })).toBeVisible()
  await expect.poll(() => touchPoint(stop, true)).not.toBeNull()
  await tap(page, share)

  await page.addStyleTag({ content: 'html { font-size: 200%; }' })
  for (const control of [share, end, audio, stop]) {
    await expect.poll(() => touchPoint(control)).not.toBeNull()
  }
  await expect(message).toHaveValue(draft)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

for (const readEarlier of [false, true]) {
  const intent = readEarlier ? 'preserve a subsequent scroll to an older turn' : 'leave the newest turn in view'
  test(`after switching conversations, expanding images ${intent}`, async ({ page }, info) => {
    const { origin, campaign, feed, stop } = await openChat(page, 667, 375)
    const stopped = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/reveals/stop'))
    await stop.tap()
    expect((await stopped).ok()).toBe(true)
    const secondImage = 'Harbour entrance at low tide'
    const second = await prepareThread(page.request, origin, campaign, secondImage)
    await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBeGreaterThan(0)
    await feed.focus()
    await page.keyboard.press('Home')
    await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBe(0)
    await expect(page.getByRole('button', { name: 'Jump to latest' })).toBeVisible()

    await page.getByRole('button', { name: 'Canvas', exact: true }).tap()
    await expect(page.getByRole('heading', { name: 'Vashti', exact: true })).toBeVisible()
    const chat = page.getByRole('button', { name: 'Chat', exact: true })
    await chat.tap()
    await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBe(0)
    await expect(page.getByRole('button', { name: 'Jump to latest' })).toBeVisible()

    // Follow the other conversation's supported workspace link in the same document.
    const target = new URL(page.url())
    const params = new URLSearchParams(target.hash.slice(1))
    params.set('conversation', second.conversationId)
    target.hash = params.toString()
    const originalPage = await page.evaluateHandle(() => document)
    let release = () => {}
    const held = new Promise<void>(resolve => { release = resolve })
    let requests = 0
    let secondResponseReady = false
    await page.route(second.statusUrl, async route => {
      const late = ++requests === 2
      const response = await route.fetch()
      if (late) {
        secondResponseReady = true
        await held
      }
      await route.fulfill({ response })
    })
    try {
      const read = page.waitForResponse(r => r.url().endsWith(`/conversations/${second.conversationId}/timeline`))
      await page.goto(target.href)
      expect((await read).ok()).toBe(true)
      await chat.tap()
      expect(await originalPage.evaluate(previous => previous === document)).toBe(true)
      const images = feed.getByRole('img', { name: secondImage, exact: true })
      await expect(images).toHaveCount(1)
      await expect.poll(() => secondResponseReady).toBe(true)
      const jump = page.getByRole('button', { name: 'Jump to latest' })
      if (readEarlier) {
        await images.first().evaluate(image => (image as HTMLImageElement).decode())
        await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBeGreaterThan(0)
        await feed.focus()
        await page.keyboard.press('Home')
        await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBe(0)
        await expect(jump).toBeVisible()
      }
      release()
      await expect(images).toHaveCount(2)
      await images.evaluateAll(nodes => Promise.all(nodes.map(image => (image as HTMLImageElement).decode())))
      // Let both the image layout and its queued scroll/resize notifications reach the app.
      await page.evaluate(() => new Promise<void>(resolve => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()))
      }))
      if (readEarlier) {
        await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBe(0)
        await expect(jump).toBeVisible()
        await page.screenshot({ path: info.outputPath('expanded-images-reader.png'), scale: 'css', animations: 'disabled' })
        await jump.tap()
      }
      await expect.poll(() => feed.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(3)
      await expect(jump).toBeHidden()
      if (!readEarlier) {
        await page.screenshot({ path: info.outputPath('expanded-images-latest.png'), scale: 'css', animations: 'disabled' })
      }
    } finally {
      release()
      await originalPage.dispose()
    }
  })
}

test('changing only the phone height preserves keyboard access to live Stop and the focused draft', async ({ page }, info) => {
  const origin = fixture('PLAYER_URL')
  const campaign = fixture('MEDIA_CAMPAIGN')
  await page.context().addCookies([{ name: 'gga_session', value: fixture('MEDIA_OWNER_COOKIE'), url: origin + '/' }])
  // Let the first real reveal read establish the empty table before the older
  // service's refused stream and absent aggregate snapshot trigger a fresh read.
  let refuseStream = () => {}
  const streamGate = new Promise<void>(resolve => { refuseStream = resolve })
  let releaseReveal = () => {}
  const revealGate = new Promise<void>(resolve => { releaseReveal = resolve })
  let revealReads = 0
  await page.route(`**/campaigns/${campaign}/stream`, async route => {
    await streamGate
    await route.fulfill({ status: 503, headers: { 'Retry-After': '30' } })
  })
  await page.route(`**/campaigns/${campaign}/snapshot`, route => route.fulfill({ status: 404 }))
  await page.route(`**/campaigns/${campaign}/sessions/*/audio`, route => route.fulfill({ status: 503 }))
  await page.route(`**/campaigns/${campaign}/reveals`, async route => {
    const initial = ++revealReads === 1
    const response = await route.fetch()
    if (!initial) await revealGate
    await route.fulfill({ response })
  })
  const split = page.getByRole('region', { name: 'Live table audio' }).getByRole('button', { name: 'Stop all' })
  const combined = page.getByRole('group', { name: 'Live at the table' }).getByRole('button', { name: 'Stop all' })
  const reveal = page.getByRole('button', { name: 'Reveal to party' })
  try {
    await page.setViewportSize({ width: 844, height: 600 })
    await page.goto(`${origin}/workspace#campaign=${campaign}&document=${fixture('MEDIA_PUBLIC_DOCUMENT')}`)
    await expect(reveal).toBeVisible()
    await page.keyboard.press('Tab')
    await split.focus()
    await expect(split).toBeFocused()
    await page.setViewportSize({ width: 844, height: 390 })
    await expect(combined).toBeFocused()
    refuseStream()
    await expect(page.locator('.reveal-indicator[data-state="unknown"]')).toBeVisible()
    await page.setViewportSize({ width: 844, height: 600 })
    // The same focused DOM control is now reveal-only. The separate audio Stop
    // remains usable when the confirmed empty picture removes that reveal control.
    const revealStop = page.getByRole('group', { name: 'What the table sees' }).getByRole('button', { name: 'Stop all' })
    await expect(revealStop).toBeFocused()
    await expect(split).toBeVisible()
    releaseReveal()
    await expect(reveal).toBeVisible()
    await expect(revealStop).toBeHidden()
    await expect(split).toBeFocused()
    await page.screenshot({ path: info.outputPath('live-audio-stop-focus.png'), scale: 'css', animations: 'disabled' })
    const stop = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/audio/stop'))
    await page.keyboard.press('Enter')
    const ack = await stop
    expect(ack.status()).toBe(200)
    expect(await ack.json()).toMatchObject([{ slot: 'ambience', playing: null }, { slot: 'one_shot', playing: null }])
  } finally {
    refuseStream()
    releaseReveal()
  }

  await page.getByRole('button', { name: 'Chat', exact: true }).tap()
  const composer = page.getByRole('textbox', { name: 'Message', exact: true })
  await composer.fill('Check the tide marks.')
  await page.setViewportSize({ width: 844, height: 390 })
  await expect(combined).toBeVisible()
  await expect(composer).toBeFocused()
  await expect(composer).toHaveValue('Check the tide marks.')
})
