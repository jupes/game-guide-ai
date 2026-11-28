import { randomUUID } from 'node:crypto'
import { expect, test, type Locator } from '@playwright/test'
import { decodeQrScreenshot } from '../e2e/qrScreenshot'
import { TableSessionAnswerSchema } from '../src/gm/contracts'

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing wide workspace fixture ${name}`)
  return value
}

// Pills have transparent corners. Probe their four edges, and the four
// inset corners of rectangular fields and QR images, in addition to the center.
function reachable(control: Locator) {
  return control.evaluate(el => {
    const r = el.getBoundingClientRect()
    if (r.width < 16 || r.height < 16) return false
    const x = r.x + r.width / 2, y = r.y + r.height / 2
    const edges = el.tagName === 'BUTTON'
      ? [[r.left + 4, y], [r.right - 4, y], [x, r.top + 4], [x, r.bottom - 4]]
      : [[r.left + 6, r.top + 6], [r.right - 6, r.top + 6], [r.left + 6, r.bottom - 6], [r.right - 6, r.bottom - 6]]
    return [[x, y], ...edges]
      .every(([x, y]) => el.contains(document.elementFromPoint(x, y)))
  })
}

async function scanVisibleQr(qr: Locator) {
  // Capture the visible page pixels. An element screenshot could scroll a clipped
  // ancestor on our behalf and decode an image a person cannot actually scan.
  const box = await qr.boundingBox()
  if (!box) throw new Error('The table QR code has no rendered box')
  const png = await qr.page().screenshot({ clip: box, animations: 'disabled', scale: 'css' })
  return decodeQrScreenshot(qr.page(), png)
}

test('wide Chat, canvas and live controls remain usable while sharing a table address', async ({ page }, info) => {
  const origin = fixture('PLAYER_URL'), campaign = fixture('MEDIA_CAMPAIGN')
  const doc = fixture('MEDIA_PUBLIC_DOCUMENT'), thread = fixture('HISTORY_THREAD')
  await page.context().addCookies([{ name: 'gga_session', value: fixture('MEDIA_OWNER_COOKIE'), url: origin + '/' }])
  const base = origin + '/campaigns/' + campaign
  const read = await page.request.get(base + '/table-session')
  const { session } = TableSessionAnswerSchema.parse(await read.json())
  if (session?.state !== 'live') throw new Error('Expected an active media table')
  const audio = `${base}/sessions/${session.session_id}/audio`
  async function post(url: string, body: object) {
    const answer = await page.request.post(url, { headers: { Origin: origin },
      data: { schema_version: 1, command_id: randomUUID(), ...body } })
    expect(answer.status(), await answer.text()).toBe(200)
  }
  let shared = false, playing = false
  try {
    await post(base + '/reveals', { session_id: session.session_id, reveal_epoch: session.reveal_epoch,
      document_id: doc, version: 1, mask: ['name'], audience: { kind: 'table' } })
    shared = true
    await post(audio + '/play', { cue_id: fixture('MEDIA_CUE'), audio_epoch: session.audio_epoch, loop: true })
    playing = true

    await page.setViewportSize({ width: 1024, height: 600 })
    await page.goto(`${origin}/workspace#campaign=${campaign}&conversation=${thread}&document=${doc}`)
    const canvas = page.getByRole('heading', { name: 'Vashti', exact: true })
    const feed = page.getByRole('region', { name: 'Conversation' })
    const message = page.getByRole('textbox', { name: 'Message', exact: true })
    const send = page.getByRole('button', { name: 'Send message' })
    const revealStop = page.getByRole('group', { name: 'What the table sees' }).getByRole('button', { name: /^Stop all/ })
    const audioStop = page.getByRole('region', { name: 'Live table audio' }).getByRole('button', { name: 'Stop all' })
    const share = page.getByRole('button', { name: 'Share table', exact: true })
    const address = page.getByRole('textbox', { name: 'Table address' })
    const expected = origin + '/table?campaign_id=' + campaign
    await expect(canvas).toBeVisible()
    await expect(page.getByText('Secret encounter', { exact: true })).toBeVisible()
    await expect(feed.getByText('Harbour log turn 50', { exact: true })).toBeAttached()
    await page.evaluate(() => document.fonts.ready)
    await message.fill('Wait for the tide.')

    for (const [width, height, percent] of [[1024, 600, 100], [1280, 600, 100], [1280, 768, 200], [1280, 600, 200], [1024, 600, 200]]) {
      await page.setViewportSize({ width, height })
      await page.evaluate(scale => { document.documentElement.style.fontSize = scale + '%' }, percent)
      await expect.poll(() => page.evaluate(() => getComputedStyle(document.documentElement).fontSize)).toBe(percent === 200 ? '32px' : '16px')
      await expect.poll(() => reachable(share)).toBe(true)
      await share.click()
      await expect(address).toHaveValue(expected)
      await expect(canvas).toBeInViewport()
      for (const control of [message, send, revealStop, audioStop]) {
        await expect.poll(() => reachable(control), { message: `${control} at ${width}×${height}, ${percent}% text` }).toBe(true)
      }
      expect(await feed.evaluate(el => el.clientHeight)).toBeGreaterThanOrEqual(44)
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      if (width !== 1024 || percent !== 200) await share.click()
    }

    await feed.focus()
    await page.keyboard.press('Home')
    await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBe(0)
    await page.keyboard.press('PageDown')
    await expect.poll(() => feed.evaluate(el => el.scrollTop)).toBeGreaterThan(0)
    await message.click()
    await expect(message).toBeFocused()
    await send.focus()
    await page.keyboard.press('Shift+Tab')
    await expect(message).toBeFocused()
    await page.keyboard.press('End')
    await page.keyboard.type(' Bring a lantern.')
    const draft = 'Wait for the tide. Bring a lantern.'
    await expect(message).toHaveValue(draft)
    await expect.poll(() => message.evaluate((el: HTMLTextAreaElement) => {
      const row = el.closest('.aether-field__row')!
      return el.matches(':focus-visible') && Number.parseFloat(getComputedStyle(row).borderBottomWidth) >= 2 &&
        el.selectionStart === el.value.length && el.selectionEnd === el.value.length &&
        getComputedStyle(el).caretColor !== 'transparent'
    })).toBe(true)
    await page.screenshot({ path: info.outputPath('wide-chat-200.png'), scale: 'css', caret: 'initial', animations: 'disabled' })

    // Reach the disclosure's controls through native keyboard navigation, then
    // wheel its scrollable content far enough to scan the complete displayed QR.
    await share.focus()
    await page.keyboard.press('Tab')
    await expect(address).toBeFocused()
    expect(await reachable(address)).toBe(true)
    await page.keyboard.press('Tab')
    const copy = page.getByRole('button', { name: 'Copy link' })
    await expect(copy).toBeFocused()
    expect(await reachable(copy)).toBe(true)
    await page.keyboard.press('Tab')
    const show = page.getByRole('button', { name: 'Show QR code' })
    await expect(show).toBeFocused()
    expect(await reachable(show)).toBe(true)
    await page.keyboard.press('Enter')
    const qr = page.getByRole('img', { name: 'QR code for the player table' })
    await expect(qr).toBeAttached()
    if (!await reachable(qr)) {
      const scrollArea = await qr.evaluate(el => {
        const target = el.getBoundingClientRect()
        for (let parent = el.parentElement; parent; parent = parent.parentElement) {
          if (parent.scrollHeight > parent.clientHeight && ['auto', 'scroll'].includes(getComputedStyle(parent).overflowY)) {
            const r = parent.getBoundingClientRect()
            return { x: target.left + target.width / 2, y: r.top + r.height / 2,
              delta: Math.round(target.top + target.height / 2 - (r.top + r.height / 2)) }
          }
        }
        throw new Error('The entire QR code must be accessible in a user-scrollable region')
      })
      await page.mouse.move(scrollArea.x, scrollArea.y)
      await page.mouse.wheel(0, scrollArea.delta)
    }
    await expect.poll(() => reachable(qr)).toBe(true)
    expect(await scanVisibleQr(qr)).toBe(expected)
    await expect.poll(() => reachable(revealStop)).toBe(true)
    await expect.poll(() => reachable(message)).toBe(true)
    await page.screenshot({ path: info.outputPath('wide-table-qr-200.png'), scale: 'css', animations: 'disabled' })
    const stopped = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/reveals/stop'))
    await revealStop.click()
    expect((await stopped).status()).toBe(200)
    await expect(revealStop).toBeHidden()
    shared = false
    await expect.poll(() => reachable(audioStop)).toBe(true)
    await share.click()
    await expect(address).toBeHidden()
    await expect(message).toHaveValue(draft)
    await expect(canvas).toBeInViewport()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    const quiet = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/audio/stop'))
    await audioStop.click()
    expect((await quiet).status()).toBe(200)
    playing = false
  } finally {
    if (shared) await post(base + '/reveals/stop', { scope: 'all' })
    if (playing) await post(audio + '/stop', { cue_id: null })
  }
})
