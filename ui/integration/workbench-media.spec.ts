import { randomBytes } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test'
import { TableSessionAnswerSchema, TableSnapshotSchema } from '../src/gm/contracts'

// An 8 × 8 solid purple image with no metadata.
const png = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGNsYGhgwAaYsIoOWgkAzQgBEJwaof4AAAAASUVORK5CYII=',
  'base64',
)

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing table integration fixture ${name}`)
  return value
}

async function shareFixtureDocument(request: APIRequestContext, origin: string, campaign: string) {
  const base = `${origin}/campaigns/${campaign}`
  const current = await request.get(base + '/table-session')
  expect(current.status()).toBe(200)
  const { session } = TableSessionAnswerSchema.parse(await current.json())
  if (session?.state !== 'live') throw new Error('The media fixture needs a live table')
  const shared = await request.post(base + '/reveals', {
    headers: { Origin: origin },
    data: {
      schema_version: 1, command_id: randomBytes(16).toString('base64url'),
      session_id: session.session_id, reveal_epoch: session.reveal_epoch,
      document_id: fixture('MEDIA_PUBLIC_DOCUMENT'), version: 1, mask: ['name'], audience: { kind: 'table' },
    },
  })
  expect(shared.status(), await shared.text()).toBe(200)
}

async function publicSlot(request: APIRequestContext, origin: string, campaign: string) {
  const snapshot = await request.get(`${origin}/table/snapshot?campaign_id=${campaign}`)
  expect(snapshot.status()).toBe(200)
  const { frames } = TableSnapshotSchema.parse(await snapshot.json())
  const slot = frames.find(frame => frame.event === 'snapshot')?.slots.find(item => item.slot === 'table')
  if (!slot) throw new Error('Expected a live public table slot on the second service')
  return slot
}

function measureTarget(target: Locator) {
  return target.evaluate(button => {
    const { left, right, top, bottom, width, height } = button.getBoundingClientRect()
    // Check the centre and four near-corners inside the rounded button shape.
    const points = [[left + width / 2, top + height / 2], [left + 9, top + 9], [right - 9, top + 9],
      [left + 9, bottom - 9], [right - 9, bottom - 9]]
    const misses = points.map(([x, y]) => document.elementFromPoint(x, y))
      .filter(hit => !button.contains(hit)).map(hit => hit?.className ?? 'outside viewport')
    return { width, height, reachable: misses.length === 0, misses }
  })
}

async function tapPreview(page: Page, preview: Locator) {
  // A tall thumbnail may be only partly visible in the scrolling phone conversation.
  await preview.scrollIntoViewIfNeeded()
  const point = await preview.evaluate(button => {
    const r = button.getBoundingClientRect()
    const x = r.left + r.width / 2
    for (let y = Math.max(0, r.top) + 4; y < Math.min(innerHeight, r.bottom) - 4; y += 4) {
      if (button.contains(document.elementFromPoint(x, y))) return { x, y }
    }
    return null
  })
  if (!point) throw new Error('No visible part of the image preview accepts a tap')
  await page.touchscreen.tap(point.x, point.y)
}

async function stopFromImage(
  page: Page, dialog: Locator, campaign: string, peer: string,
  options: { touch: boolean; keyboard?: boolean; screenshot?: string; loseAck?: boolean },
) {
  const live = page.locator('.app-header').getByRole('group', { name: 'Live at the table', exact: true })
  const stop = options.keyboard
    ? dialog.getByRole('button', { name: 'Stop all table sharing' })
    : live.getByRole('button', { name: 'Stop all', exact: true })
  await expect(live).toBeVisible()
  await expect(stop).toBeVisible()
  const before = await publicSlot(page.request, peer, campaign)
  expect(before.content).not.toBeNull()
  if (options.keyboard) {
    // Reach the modal's own Stop via its normal Tab order.
    for (let key = 0; key < 8 && !(await stop.evaluate(el => el === document.activeElement)); key++) {
      await page.keyboard.press('Tab')
      expect(await dialog.evaluate(el => el.contains(document.activeElement))).toBe(true)
    }
    await expect(stop).toBeFocused()
  } else {
    // A clipped button or an overlay above any edge is not a touch target.
    const target = await measureTarget(stop)
    if (options.screenshot) await page.screenshot({ path: options.screenshot, scale: 'css', animations: 'disabled' })
    expect(target.width).toBeGreaterThanOrEqual(44)
    expect(target.height).toBeGreaterThanOrEqual(44)
    expect(target.misses).toEqual([])
  }

  const url = new URL(`/campaigns/${campaign}/reveals/stop`, page.url()).href
  let firstCommand: string | undefined
  let committed = false
  let release = () => {}
  const pending = new Promise<void>(resolve => { release = resolve })
  if (options.loseAck) {
    // Commit on the real server, then drop only the browser's acknowledgement.
    await page.route(url, async route => {
      firstCommand = route.request().postDataJSON().command_id
      committed = (await route.fetch()).status() === 200
      await pending
      await route.abort('failed')
    }, { times: 1 })
  }
  const acknowledged = page.waitForResponse(response =>
    response.url() === url && response.request().method() === 'POST' && response.ok())
  try {
    if (options.keyboard) await page.keyboard.press('Enter')
    else if (options.touch) await stop.tap()
    else await stop.click()
    if (options.loseAck) {
      await expect.poll(() => committed).toBe(true)
      await expect(dialog).toBeVisible()
      await expect(live).toBeVisible()
      expect((await publicSlot(page.request, peer, campaign)).content).toBeNull()
      expect(await dialog.evaluate(el => el.contains(document.activeElement)
        || document.activeElement?.matches('.reveal-indicator__button--stop'))).toBe(true)
    }
  } finally {
    release()
  }
  const command = (await acknowledged).request().postDataJSON()
  expect(command).toMatchObject({ scope: 'all' })
  if (options.loseAck) {
    expect(firstCommand).toEqual(expect.any(String))
    expect(command.command_id).toBe(firstCommand)
  }
  const after = await publicSlot(page.request, peer, campaign)
  expect(after.content).toBeNull()
  expect(after.seq).toBeGreaterThan(before.seq)
  await expect(dialog).toBeVisible()
  await expect(live).toHaveCount(0)
  await expect(stop).toHaveCount(0)
  await expect.poll(() => dialog.evaluate(el => el.contains(document.activeElement))).toBe(true)
}

test('only the owning GM can load a private image, and deletion revokes it on both services',
  async ({ context, page }) => {
    const writeOrigin = fixture('PLAYER_URL')
    const readOrigin = fixture('SCREEN_URL')
    const campaign = fixture('CAMPAIGN')
    const collection = `/campaigns/${campaign}/assets`
    const signIn = (role: string) => context.addCookies([
      { name: 'gga_session', value: fixture(`${role}_COOKIE`), url: writeOrigin + '/' },
    ])

    await signIn('OWNER')
    const reserved = await context.request.post(writeOrigin + collection, {
      headers: { Origin: writeOrigin },
      data: {
        schema_version: 1,
        campaign_id: campaign,
        command_id: randomBytes(16).toString('base64url'),
        kind: 'image',
        media_type: 'image/png',
        size_bytes: png.length,
        alt: 'Purple square',
      },
    })
    expect(reserved.status(), await reserved.text()).toBe(201)
    const { asset_id: asset } = await reserved.json() as { asset_id: string }
    const assetPath = `${collection}/${asset}`
    const original = readOrigin + assetPath
    const thumbnail = original + '?rendition=thumb'
    const uploaded = await context.request.put(writeOrigin + assetPath + '/bytes', {
      headers: { Origin: writeOrigin, 'Content-Type': 'image/png' },
      data: png,
    })
    expect(uploaded.status(), await uploaded.text()).toBe(200)
    expect(await uploaded.json()).toMatchObject({ state: 'ready', width: 8, height: 8 })
    const staleDiscard = await context.request.delete(original + '/attachment-intent', { headers: { Origin: readOrigin } })
    expect(staleDiscard.status()).toBe(204)

    const image = await page.goto(thumbnail)
    expect(image?.status()).toBe(200)
    expect(image?.headers()).toMatchObject({ 'content-type': 'image/webp', 'cache-control': 'no-store' })
    await expect(page.locator('img')).toHaveJSProperty('naturalWidth', 8)
    const range = await context.request.get(original, { headers: { Range: 'bytes=0-7' } })
    expect(range.status()).toBe(206)
    expect(range.headers()).toMatchObject({ 'content-type': 'image/png', 'cache-control': 'no-store' })
    expect(await range.body()).toEqual(png.subarray(0, 8))

    for (const [role, status] of [['PLAYER', 403], ['OTHER_GM', 404], ['SIGNED_OUT', 401]] as const) {
      if (role === 'SIGNED_OUT') await context.clearCookies()
      else await signIn(role)
      for (const url of [original, thumbnail]) {
        const refused = await context.request.get(url)
        expect(refused.status(), `${role} reads ${url}`).toBe(status)
        expect(refused.headers()['content-type']).toContain('application/json')
      }
    }

    await signIn('OWNER')
    const deleted = await context.request.delete(writeOrigin + assetPath, { headers: { Origin: writeOrigin } })
    expect(deleted.status()).toBe(204)
    for (const url of [writeOrigin + assetPath, original, thumbnail]) {
      expect((await context.request.get(url)).status()).toBe(404)
    }
  })

test('a GM discards a rejected upload and reopens a fresh image form', async ({ context, page }) => {
  const origin = fixture('PLAYER_URL')
  const other = fixture('SCREEN_URL')
  const campaign = fixture('CAMPAIGN')
  await context.addCookies([{ name: 'gga_session', value: fixture('OWNER_COOKIE'), url: origin + '/' }])
  await page.goto(`${origin}/workspace#campaign=${campaign}`)
  const attach = page.getByRole('button', { name: 'Attach image', exact: true })
  await attach.click()
  const form = page.getByRole('dialog', { name: 'Attach image to GM thread' })
  await form.getByLabel('Image file').setInputFiles({
    name: 'archive.png', mimeType: 'image/png', buffer: Buffer.from('Plain notes saved with the wrong extension.'),
  })
  const description = 'Notes for the Tidepool map'
  await form.getByLabel('Image description').fill(description)
  const upload = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/bytes'))
  await form.getByRole('button', { name: 'Add to GM thread' }).click()
  const refused = await upload
  expect(refused.status()).toBe(415)
  const { asset_id } = await refused.json() as { asset_id: string }
  const path = `/campaigns/${campaign}/assets/${asset_id}`
  const status = other + path + '/status'
  expect(await (await context.request.get(status)).json()).toMatchObject({ state: 'failed', alt: description })
  const discarded = page.waitForResponse(response =>
    response.request().method() === 'DELETE' && response.url() === origin + path + '/attachment-intent')
  await form.getByRole('button', { name: 'Discard upload and edit' }).click()
  expect((await discarded).status()).toBe(204)
  const missing = await context.request.get(status)
  expect(missing.status()).toBe(404)
  expect(await missing.json()).toMatchObject({ detail: { code: 'not_found' } })
  await form.getByRole('button', { name: 'Close', exact: true }).click()
  await attach.click()
  await expect(form.getByLabel('Image description')).toHaveValue('')
})

test('a GM attaches and links images, stops sharing in their viewer, and reopens the same handout', async ({ context, page, hasTouch }, info) => {
  const origin = fixture('PLAYER_URL')
  const other = fixture('SCREEN_URL')
  const campaign = fixture('MEDIA_CAMPAIGN')
  if (info.project.name === 'workbench-media-desktop') await page.setViewportSize({ width: 1280, height: 960 })
  await context.addCookies([{ name: 'gga_session', value: fixture('MEDIA_OWNER_COOKIE'), url: origin + '/' }])
  await shareFixtureDocument(context.request, origin, campaign)
  const generated: string[] = []
  const collection = `/campaigns/${campaign}/assets`
  const reservations: string[] = []
  page.on('request', request => {
    const path = new URL(request.url()).pathname
    if (request.method() !== 'POST') return
    if (path === '/chat' || path.endsWith('/tool-invocations')) generated.push(path)
    if (path === collection || path === `${collection}/attachment-intents`) reservations.push(path)
  })

  await page.goto(`${origin}/workspace#campaign=${campaign}`)
  await page.getByRole('button', { name: 'Attach image', exact: true }).click()
  const upload = page.getByRole('dialog', { name: 'Attach image to GM thread' })
  await upload.getByLabel('Use as').selectOption('map')
  const file = fileURLToPath(new URL('./fixtures/tidepool-archive.png', import.meta.url))
  await upload.getByLabel('Image file').setInputFiles(file)
  const alt = 'Map of the lower floor of the Tidepool Archive'
  await upload.getByLabel('Image description').fill(alt)
  const attached = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/attach'))
  await upload.getByRole('button', { name: 'Add to GM thread' }).click()
  const response = await attached
  expect(response.status()).toBe(200)
  const entry = await response.json() as { entry_id: string; asset_id: string; use: string; entry_kind: string }
  expect(entry).toMatchObject({ use: 'map', entry_kind: 'attached_image' })
  expect(reservations).toEqual([`${collection}/attachment-intents`])
  const { conversation_id: thread } = response.request().postDataJSON() as { conversation_id: string }

  // A close from an older tab can arrive after the durable thread attachment commits.
  const lateDiscard = await context.request.delete(`${other}/campaigns/${campaign}/assets/${entry.asset_id}/attachment-intent`,
    { headers: { Origin: other } })
  expect(lateDiscard.status()).toBe(204)

  const expand = page.getByRole('button', { name: 'Expand image', exact: true })
  await expect(expand).toHaveCount(1)
  await expect(page.getByRole('img', { name: alt })).toBeVisible()
  await expand.focus()
  await page.keyboard.press('Enter')
  const viewer = page.getByRole('dialog', { name: 'Map', exact: true })
  await expect(viewer.getByRole('img', { name: alt })).toHaveJSProperty('naturalWidth', 500)
  await expect(page.getByRole('dialog')).toHaveCount(1)
  await stopFromImage(page, viewer, campaign, other, {
    touch: hasTouch, screenshot: info.outputPath('gm-map-viewer.png'), loseAck: true,
  })
  await page.keyboard.press('Escape')
  await expect(viewer).toBeHidden()
  await expect(expand).toBeFocused()
  await expect(page.getByRole('button', { name: 'Save as handout' })).toBeVisible()
  await expand.evaluate(button => button.parentElement?.scrollIntoView({ block: 'center' }))
  await page.screenshot({ path: info.outputPath('gm-map-thread.png'), scale: 'css', animations: 'disabled' })

  async function save() {
    const saved = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith(`/${entry.entry_id}/promote`))
    await page.getByRole('button', { name: 'Save as handout' }).click()
    const result = await saved
    expect(result.ok()).toBe(true)
    return await result.json() as { document_id: string; data: { portrait: { asset_id: string } } }
  }
  const first = await save()
  expect(first.data.portrait.asset_id).toBe(entry.asset_id)
  await expect(page.getByRole('button', { name: 'Open handout' })).toBeVisible()

  await page.goto(`${other}/workspace#campaign=${campaign}&conversation=${thread}`)
  await expect(expand).toHaveCount(1)
  await expect(page.getByRole('img', { name: alt })).toBeVisible()
  expect((await save()).document_id).toBe(first.document_id)
  await expect(page.getByRole('button', { name: 'Open handout' })).toBeVisible()
  await expand.click()
  await expect(viewer.getByRole('img', { name: alt })).toHaveJSProperty('naturalWidth', 500)
  await page.screenshot({ path: info.outputPath('gm-map-after-reopen.png'), scale: 'css', animations: 'disabled' })
  await viewer.getByRole('button', { name: 'Close', exact: true }).click()

  const name = `Archive keeper ${info.project.name === 'workbench-media-desktop' ? 'Rowan' : 'Mira'}`
  const documents = `${other}/campaigns/${campaign}/documents`
  const npc = await context.request.post(documents, {
    headers: { Origin: other },
    data: { schema_version: 1, command_id: randomBytes(16).toString('base64url'), campaign_id: campaign,
      type: 'npc', type_version: 1, data: { name } },
  })
  expect(npc.ok()).toBe(true)
  const { document_id: npcId } = await npc.json() as { document_id: string }
  await shareFixtureDocument(context.request, other, campaign)
  // A fixture API request runs outside the GM's tab. Mount the page against its new live picture.
  await page.reload()
  if (hasTouch) await tapPreview(page, expand)
  else await expand.click()
  await viewer.getByRole('button', { name: 'Link to document' }).click()
  const originalSize = page.viewportSize()
  if (hasTouch) await page.setViewportSize({ width: 667, height: 375 })
  const close = viewer.getByRole('button', { name: 'Close', exact: true })
  await expect.poll(() => measureTarget(close)).toMatchObject({ reachable: true })
  const documentSelect = viewer.getByRole('combobox', { name: 'Document', exact: true })
  await expect(documentSelect).toBeVisible()
  if (info.project.name === 'table-stream-chromium' && !(await measureTarget(documentSelect)).reachable) {
    // Exercise genuine touch scrolling in the short landscape viewer.
    const region = (await viewer.boundingBox())!
    const touch = await context.newCDPSession(page)
    try {
      for (let attempt = 0; attempt < 5 && !(await measureTarget(documentSelect)).reachable; attempt++) {
        const field = (await documentSelect.boundingBox())!
        const direction = field.y + field.height / 2 > region.y + region.height / 2 ? -1 : 1
        const x = region.x + region.width * 0.75
        const y = region.y + region.height * (direction < 0 ? 0.85 : 0.15)
        await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] })
        for (let step = 1; step <= 8; step++) {
          await touch.send('Input.dispatchTouchEvent', { type: 'touchMove',
            touchPoints: [{ x, y: y + direction * step / 8 * region.height * 0.7 }] })
          await page.evaluate(() => new Promise<void>(done => requestAnimationFrame(() => done())))
        }
        await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      }
      await expect.poll(() => measureTarget(documentSelect)).toMatchObject({ reachable: true })
    } finally {
      await touch.detach()
    }
  }
  await documentSelect.selectOption({ label: name })
  await stopFromImage(page, viewer, campaign, origin, {
    touch: hasTouch, screenshot: info.outputPath('gm-link-with-live-sharing.png'),
  })
  await expect(documentSelect).toHaveValue(npcId)
  await close.click()
  if (hasTouch && originalSize) await page.setViewportSize(originalSize)
  // The ordinary canvas link and reuse workflow also works outside a live session.
  await page.getByRole('button', { name: 'End session', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Start session', exact: true })).toBeVisible()

  await page.goto(`${other}/workspace#campaign=${campaign}&conversation=${thread}&document=${npcId}`)
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  const switchToChat = page.getByRole('button', { name: 'Chat', exact: true })
  const switchToCanvas = page.getByRole('button', { name: 'Canvas', exact: true })
  if (await switchToChat.isVisible()) await switchToChat.click()
  await page.getByRole('button', { name: 'Link to document' }).click()
  await documentSelect.selectOption({ label: name })
  await viewer.getByRole('button', { name: 'Link image', exact: true }).click()
  await expect(viewer.getByRole('status')).toContainText('Image linked to document.')
  const linked = await context.request.get(`${origin}/campaigns/${campaign}/documents/${npcId}`)
  expect(await linked.json()).toMatchObject({ data: { name, portrait: { asset_id: entry.asset_id } } })
  await close.click()
  if (await switchToCanvas.isVisible()) await switchToCanvas.click()
  await expect(page.locator('.canvas-host').getByRole('img', { name: alt })).toBeVisible()
  if (await switchToChat.isVisible()) await switchToChat.click()
  await page.getByRole('button', { name: 'Attach image', exact: true }).click()
  await upload.getByRole('checkbox', { name: 'Use the open document’s image' }).check()
  const reused = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/attach'))
  await upload.getByRole('button', { name: 'Add to GM thread' }).click()
  const portrait = await reused
  expect(portrait.status()).toBe(200)
  expect(await portrait.json()).toMatchObject({ entry_kind: 'attached_image', use: 'portrait', asset_id: entry.asset_id })
  await expect(expand).toHaveCount(2)
  await page.getByRole('button', { name: 'Start session', exact: true }).click()
  await expect(page.getByRole('button', { name: 'End session', exact: true })).toBeVisible()
  await shareFixtureDocument(context.request, other, campaign)
  await page.reload()
  if (hasTouch) await switchToChat.click()
  // The appended card is a portrait of the same asset, with the existing map above it.
  const portraitPreview = page.getByRole('button', { name: 'Expand image', description: /^Portrait\b/ })
  await portraitPreview.press('Enter')
  const portraitViewer = page.getByRole('dialog', { name: 'Portrait', exact: true })
  await stopFromImage(page, portraitViewer, campaign, origin, { touch: hasTouch, keyboard: true })
  await page.keyboard.press('Shift+Tab')
  await expect(portraitViewer.getByRole('button', { name: 'Link to document' })).toBeFocused()
  if (!hasTouch) {
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(page.locator('.workspace-shell')).toHaveAttribute('data-layout', 'narrow')
  }
  await page.keyboard.press('Escape')
  await expect(portraitViewer).toBeHidden()
  await expect(portraitPreview).toBeFocused()
  if (!hasTouch) await expect(switchToChat).toHaveAttribute('aria-pressed', 'true')
  expect(reservations).toEqual([`${collection}/attachment-intents`])
  expect(generated).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})
