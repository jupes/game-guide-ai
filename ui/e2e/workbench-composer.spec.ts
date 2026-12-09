import { readFile } from 'node:fs/promises'
import type { Page } from '@playwright/test'
import { expect, test } from './fixtures'
import { CAMPAIGN, CAMPAIGN_ID, DOCUMENT, DOCUMENT_ID, DOCUMENT_TITLE, HISTORY, installWorkbenchRoutes } from './workbenchStubs'
import { DocumentHistoryPageSchema, DocumentSchema, DocumentVersionSchema, PlayerDocumentCopyRequestSchema, TIMELINE_PAGE_MAX_ITEMS, TOOL_IDS, type AssetRef, type DocumentTypeId, type EditRequest, type FieldPatchRequest, type PlayerDocumentCopyRequest, type TableSession, type TimelineEntry, type ToolInvocationRequest } from '../src/gm/contracts'
import { cardResult, documentResult, TOOL_CARD_FIXTURES, toolInvocation } from '../src/gm/laneFixtures'
import { liveFixture, pictureFixture } from '../src/gm/revealFixtures'

const THREAD = 'cnv_e2eWorkbenchThread00000001'
const ENTRY = 'entry_e2eWorkbenchTool00000001'
const RULES_ENTRY = 'ent_e2eRulesBibliography00001'
const WORKSPACE = `/workspace#campaign=${CAMPAIGN_ID}&conversation=${THREAD}`
const thread = {
  schema_version: 1, conversation_id: THREAD, campaign_id: CAMPAIGN_ID, started_mode: 'gm',
  title: null, created_at: '2026-09-16T19:20:11Z', updated_at: null, archived_at: null,
}

test.use({ hasTouch: true })

async function prepWorkbench(page: Page): Promise<void> {
  await page.setViewportSize({ width: 375, height: 812 })
  await page.route('**/auth/me', (route) => route.fulfill({
    json: { email: 'composer-e2e@example.com', role: 'dm' },
  }))
  await installWorkbenchRoutes(page)
  await page.route('**/models', (route) => route.fulfill({ json: {
    default: 'auto', models: [{ id: 'auto', display_name: 'Automatic' }],
  } }))
  await page.route((url) => /\/(reveals|table-session|attachments)$/.test(url.pathname),
    (route) => route.fulfill({ status: 404, json: {} }))
  await page.route((url) => url.pathname.endsWith('/assets/upload-capability'),
    (route) => route.fulfill({ status: 404, json: {} }))
  await page.route((url) => url.pathname === '/conversations' && !url.searchParams.has('campaign_id'),
    (route) => route.fulfill({ json: { schema_version: 1, items: [], next_cursor: null } }))
  await page.route('**/metrics/ui', (route) => route.fulfill({ status: 204 }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}`, (route) => route.fulfill({ json: thread }))
}

interface ObservedMetricPoint {
  name: string
}

async function collectDocumentExportMetrics(page: Page): Promise<ObservedMetricPoint[]> {
  const exports: ObservedMetricPoint[] = []
  // WebKit's interception does not expose beacon bodies. Exercise the existing
  // keepalive transport so the browser assertions can read the actual payload.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'sendBeacon', { configurable: true, value: () => false })
  })
  await page.route('**/metrics/ui', (route) => {
    const { points } = route.request().postDataJSON() as { points: ObservedMetricPoint[] }
    exports.push(...points.filter((point) => point.name === 'ui.workbench.document_export_requested'))
    return route.fulfill({ status: 204 })
  })
  return exports
}

async function expectDocumentExportMetrics(
  page: Page, points: ObservedMetricPoint[], type: DocumentTypeId, variants: string[],
): Promise<void> {
  await page.evaluate(() => window.dispatchEvent(new Event('pagehide')))
  await expect.poll(() => points).toEqual(variants.map((variant) => ({
    name: 'ui.workbench.document_export_requested', kind: 'categorical', unit: 'category',
    value: variant, labels: { document_type: type },
  })))
}

test('a narrow phone keeps its selected workspace channel in view', async ({ page }) => {
  await prepWorkbench(page)
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.setViewportSize({ width: 320, height: 700 })
  await page.goto(WORKSPACE)
  await page.evaluate(() => document.fonts.ready.then(() => true))
  const channels = page.getByRole('navigation', { name: 'Channels', exact: true })
  const gm = channels.getByRole('button', { name: 'GM', exact: true })
  const sage = channels.getByRole('button', { name: 'Sage', exact: true })
  const openNavigation = page.getByRole('button', { name: 'Open navigation', exact: true })
  const drawer = page.getByRole('dialog', { name: 'Navigation', exact: true })
  const clippedWidth = () => gm.evaluate((chip) => {
    const strip = chip.parentElement!.getBoundingClientRect()
    const { left, right } = chip.getBoundingClientRect()
    return Math.max(0, strip.left - left) + Math.max(0, right - strip.right)
  })

  await expect(gm).toHaveAttribute('aria-pressed', 'true')
  await expect.poll(clippedWidth).toBeLessThanOrEqual(1)
  expect((await gm.boundingBox())?.height).toBeGreaterThanOrEqual(44)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

  const scrollAfterManualMove = await gm.evaluate(async (chip) => {
    const strip = chip.parentElement!
    strip.scrollLeft = 0
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
    return strip.scrollLeft
  })
  expect(scrollAfterManualMove).toBe(0)

  await page.setViewportSize({ width: 390, height: 844 })
  // Keep the wide layout for a paint so the two viewport changes are delivered
  // as separate observations, as they are when someone rotates the device.
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
  await expect.poll(clippedWidth).toBeLessThanOrEqual(1)
  await page.setViewportSize({ width: 320, height: 700 })
  await expect.poll(clippedWidth).toBeLessThanOrEqual(1)

  await openNavigation.tap()
  await drawer.getByRole('button', { name: 'Sage', exact: true }).tap()
  await expect(sage).toHaveAttribute('aria-pressed', 'true')
  await openNavigation.tap()
  await drawer.getByRole('button', { name: 'GM', exact: true }).tap()
  await expect(gm).toHaveAttribute('aria-pressed', 'true')
  await expect.poll(clippedWidth).toBeLessThanOrEqual(1)
  await expect(openNavigation).toBeFocused()
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
})

test('a GM can review next-turn context beside the phone composer', async ({ page }, info) => {
  await prepWorkbench(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const filename = 'Tidepool archive notes.txt'
  const sent: string[] = []
  await page.route('**/chat', (route) => {
    sent.push(route.request().method())
    return route.fulfill({ status: 503, json: {} })
  })
  await page.route((url) => url.pathname === `/conversations/${THREAD}/attachments`, (route) => route.fulfill({ json: {
    conversation_id: THREAD,
    attachments: [{ id: 1, filename, content_type: 'text/plain', chars: 278, created_at: thread.created_at }],
  } }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/table-session`,
    (route) => route.fulfill({ json: { schema_version: 1, session: null } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/reveals`,
    (route) => route.fulfill({ json: { schema_version: 1, state: null } }))
  await page.goto(WORKSPACE)

  const trigger = page.locator('summary').filter({ hasText: /^Next-turn context$/ })
  const preview = page.locator('details').filter({ has: trigger })
  await expect(page.locator('.chat-pane__attachments').getByText(filename, { exact: true })).toBeVisible()
  await expect(trigger).toBeVisible()
  await expect.poll(async () => (await trigger.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44)
  await expect(preview.getByText(filename)).toBeHidden()
  await trigger.focus()
  await expect(trigger).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(preview.getByText(CAMPAIGN.name, { exact: true })).toBeInViewport()
  await expect(preview.getByText(filename, { exact: true })).toBeInViewport()
  await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeInViewport({ ratio: 0.95 })
  await expect(page.getByRole('button', { name: 'Send message', exact: true })).toBeInViewport({ ratio: 0.95 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: info.outputPath('gm-phone-context-preview.png'), scale: 'css', animations: 'disabled' })

  await trigger.tap()
  await expect(preview.getByText(filename)).toBeHidden()
  await page.getByRole('button', { name: 'Open navigation', exact: true }).tap()
  await page.getByRole('dialog', { name: 'Navigation', exact: true }).getByRole('button', { name: 'Sage', exact: true }).tap()
  await expect(trigger).toHaveCount(0)
  expect(sent).toEqual([])
})

test('a GM can copy, regenerate and edit a saved turn without losing the phone draft', async ({ page }, info) => {
  await prepWorkbench(page)
  const prompt = 'How do we reach the harbor?'
  const original = 'Take the **river ferry**.'
  const edited = 'How do we reach the market?'
  const requests: string[] = []
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [{
      schema_version: 1, entry_id: 'ent_e2eSavedChatTurn00001', entry_kind: 'chat', created_at: thread.created_at,
      mode: 'gm', prompt, answer: { text: original, answerable: true, sources: [], created_at: thread.created_at },
    }],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    route => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map(id => [id, null])) }))
  await page.route('**/chat', route => {
    const request = route.request().postDataJSON()
    requests.push(request.prompt)
    return route.fulfill({ json: {
      answer: request.prompt === prompt ? 'Follow the towpath.' : 'Cross the square.',
      sources: [], answerable: true, mode: 'gm', conversation_id: THREAD,
    } })
  })
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/table-session`,
    route => route.fulfill({ json: { schema_version: 1, session: null } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/reveals`,
    route => route.fulfill({ json: { schema_version: 1, state: null } }))
  // Capture the exact Markdown without requesting access to a system clipboard.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: {
      async writeText(text: string) { Reflect.set(window, 'copiedAnswer', text) },
    } })
  })
  await page.goto(WORKSPACE)
  const feed = page.getByRole('region', { name: 'Conversation', exact: true })
  const action = (name: string) => feed.getByRole('button', { name, exact: true })
  const draft = page.getByRole('textbox', { name: 'Message', exact: true })
  await expect(feed.getByText('river ferry', { exact: true })).toBeVisible()
  await draft.fill('When does it leave?')
  await action('Copy answer').tap()
  await expect.poll(() => page.evaluate(() => Reflect.get(window, 'copiedAnswer'))).toBe(original)
  await action('Regenerate answer').tap()
  await expect(feed.getByText('Follow the towpath.')).toBeVisible()
  await action('Edit prompt').tap()
  const editor = feed.getByRole('textbox', { name: 'Edited prompt' })
  await expect(editor).toHaveValue(prompt)
  await editor.fill(edited)
  await action('Send edit').tap()
  await expect(feed.getByText('Cross the square.')).toBeVisible()
  await expect(feed.getByText('Follow the towpath.')).toHaveCount(0)
  await action('Previous prompt').tap()
  await expect(feed.getByText('Follow the towpath.')).toBeVisible()
  await action('Previous answer').tap()
  await expect(feed.getByText('river ferry', { exact: true })).toBeVisible()
  await expect(draft).toHaveValue('When does it leave?')
  expect(requests).toEqual([prompt, edited])
  expect(await feed.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  await info.attach('GM message variants on a phone', {
    body: await page.screenshot({ scale: 'css', animations: 'disabled' }), contentType: 'image/png',
  })
})

test('a GM can start and end the live table from the phone workspace', async ({ page }) => {
  await prepWorkbench(page)
  const id = 'ses_e2ePhoneTableSession00001'
  let table: TableSession | null = null
  const actions: string[] = []
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((toolId) => [toolId, null])) }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/table-session`, (route) => {
    if (route.request().method() === 'POST') {
      const request = route.request().postDataJSON()
      actions.push(request.action)
      if (request.action === 'start') {
        table = {
          schema_version: 1, state: 'live', session_id: id, campaign_id: CAMPAIGN_ID,
          gen: 1, audio_epoch: 0, reveal_epoch: 0, audio: false, screens: [],
          started_at: new Date().toISOString(), ends_at: new Date(Date.now() + 3600_000).toISOString(), ended_at: null,
        }
      } else {
        expect(request).toMatchObject({ action: 'end', session_id: id })
        if (table === null) throw new Error('Only a started session can be ended')
        table = { ...table, state: 'ended', ended_at: new Date().toISOString(), reveal_epoch: 1 }
      }
    }
    return route.fulfill({ json: { schema_version: 1, session: table } })
  })
  await page.goto(WORKSPACE)
  const controls = page.getByRole('group', { name: 'Table session', exact: true })
  await controls.getByRole('button', { name: 'Start session' }).click()
  await expect(controls.getByText('Live', { exact: true })).toBeVisible()
  await controls.getByRole('button', { name: 'End session' }).click()
  await expect(controls.getByRole('button', { name: 'Start session' })).toBeVisible()
  expect(actions).toEqual(['start', 'end'])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})

test('a phone exports old and typed GM history with links instead of document bodies', async ({ page }) => {
  await prepWorkbench(page)
  const path = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  const created_at = '2026-09-18T12:00:00Z'
  const link = { title: DOCUMENT_TITLE, document_id: DOCUMENT_ID, type: 'npc', library_category: 'npcs' } as const
  const privateBody = 'PRIVATE_DOCUMENT_BODY'
  const privateSelection = 'PRIVATE_SELECTED_TEXT'
  const privateUnknown = 'PRIVATE_UNRECOGNIZED_VALUE'
  const edit = {
    schema_version: 1, entry_id: 'ent_e2eExportEdit', entry_kind: 'edit', created_at, document: link,
    scope: { kind: 'selection', field: 'wants', text: privateSelection },
    instruction: { kind: 'action', action: 'rewrite' },
    invocation: {
      schema_version: 1, invocation_id: 'inv_e2eExportEdit000001', document_id: DOCUMENT_ID, status: 'done',
      attempt: 1, cancel_requested: false, created_at, updated_at: created_at, error: null,
      result: { outcome: 'changed', prose: privateBody, suggestions: [], version_number: 4, write_revision: 6, changed_fields: ['wants'] },
    },
  }
  const doc = {
    schema_version: 1, entry_id: 'ent_e2eExportDoc', entry_kind: 'tool', created_at, brief: 'Create the ferryman',
    invocation: toolInvocation({ tool_id: 'npc', status: 'done', result: documentResult({ document: link, prose: privateBody }) }),
  }
  const chatTurn = (index: number) => ({
    schema_version: 1, entry_id: `ent_e2eExportChat${index}`, entry_kind: 'chat', created_at,
    mode: 'gm', prompt: `Question ${index}`, answer: { text: `Answer ${index}`, answerable: true, sources: [], created_at },
  })
  const latest = [edit, doc, { schema_version: 2, entry_id: 'ent_e2eExportUnknown', content: privateUnknown },
    ...Array.from({ length: TIMELINE_PAGE_MAX_ITEMS - 3 }, (_, index) => chatTurn(TIMELINE_PAGE_MAX_ITEMS - 2 - index))]
  let failOlder = true
  let holdOlder: Promise<void> | null = null
  let requestedOlder = 0
  let downloads = 0
  const documentReads: string[] = []
  page.on('download', () => { downloads += 1 })
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === path) documentReads.push(request.method())
  })

  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, async (route) => {
    const cursor = new URL(route.request().url()).searchParams.get('cursor')
    if (cursor === 'older') {
      requestedOlder += 1
      if (failOlder) return route.fulfill({ status: 503, json: {} })
      if (holdOlder) await holdOlder
      return route.fulfill({ json: { schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [chatTurn(1), chatTurn(0)] } })
    }
    return route.fulfill({ json: { schema_version: 1, conversation_id: THREAD, next_cursor: 'older', items: latest } })
  })
  await page.goto(WORKSPACE)
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
  const downloadButton = page.getByRole('button', { name: 'Export chat', exact: true })
  await downloadButton.tap()
  await expect(page.locator('.chat-pane__export-feedback')).toHaveText('Could not export the full conversation. Try again.')
  expect(downloads).toBe(0)
  expect(requestedOlder).toBe(1)

  failOlder = false
  let releaseOlder = () => {}
  holdOlder = new Promise<void>((resolve) => { releaseOlder = resolve })
  await downloadButton.tap()
  await expect.poll(() => requestedOlder).toBe(2)
  await expect(downloadButton).toHaveAttribute('aria-disabled', 'true')
  const channels = page.getByRole('navigation', { name: 'Channels', exact: true })
  const sage = channels.getByRole('button', { name: 'Sage', exact: true })
  await sage.tap()
  await expect(sage).toHaveAttribute('aria-pressed', 'true')
  await channels.getByRole('button', { name: 'GM', exact: true }).tap()
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
  await expect(downloadButton).toBeEnabled()
  const previousRead = page.waitForResponse((response) => new URL(response.url()).searchParams.get('cursor') === 'older')
  releaseOlder()
  holdOlder = null
  await previousRead
  expect(downloads).toBe(0)

  const downloading = page.waitForEvent('download')
  await downloadButton.tap()
  const download = await downloading
  expect(download.suggestedFilename()).toMatch(/^dnd-chat-.*\.json$/)
  const json = await readFile(await download.path(), 'utf8')
  const file = JSON.parse(json)
  expect(file.exchanges).toHaveLength(TIMELINE_PAGE_MAX_ITEMS - 1)
  expect(file.exchanges[0].prompt).toBe('Question 0')
  expect(file.workbench.schema_version).toBe(1)
  expect(file.workbench.entries).toHaveLength(TIMELINE_PAGE_MAX_ITEMS + 2)
  expect(file.workbench.entries[0].prompt).toBe('Question 0')
  const href = new URL(`/workspace#campaign=${CAMPAIGN_ID}&conversation=${THREAD}&document=${DOCUMENT_ID}`, page.url()).href
  expect(file.workbench.entries.at(-2).result).toEqual({ kind: 'document', document: { title: DOCUMENT_TITLE, href } })
  expect(file.workbench.entries.at(-1)).toMatchObject({
    kind: 'edit', scope: { kind: 'selection', field: 'wants' }, document: { title: DOCUMENT_TITLE, href },
  })
  expect(json).not.toContain(privateBody)
  expect(json).not.toContain(privateSelection)
  expect(json).not.toContain(privateUnknown)
  expect(downloads).toBe(1)
  expect(requestedOlder).toBe(3)
  expect(documentReads).toEqual([])
})

test('a phone downloads private Markdown and JSON from the saved canvas revision', async ({ page }) => {
  await prepWorkbench(page)
  const exportMetrics = await collectDocumentExportMetrics(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const path = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  let document = DocumentSchema.parse(DOCUMENT)
  let refuse = true
  let release = () => {}
  const save = new Promise<void>((resolve) => { release = resolve })
  const requests: string[] = []
  let downloads = 0
  page.on('download', () => { downloads += 1 })
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === path, async (route) => {
    if (route.request().method() === 'PATCH') {
      requests.push('save started')
      const { fields } = route.request().postDataJSON() as FieldPatchRequest
      await save
      document = { ...document, data: { ...document.data, ...fields }, write_revision: 5,
        version: { ...document.version, number: 3, sealed: false } }
      requests.push('saved')
    }
    return route.fulfill({ json: document })
  })
  await page.route((url) => url.pathname === `${path}/seal`, (route) => {
    requests.push('seal')
    if (refuse) return route.fulfill({ status: 503, json: {} })
    document = { ...document, version: { ...document.version, sealed: true } }
    return route.fulfill({ json: document })
  })
  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE, exact: true })
  const more = canvas.getByRole('button', { name: 'More canvas actions', exact: true })
  const options = canvas.getByRole('menu', { name: 'Export document', exact: true })
  const markdown = options.getByRole('menuitem', { name: 'GM copy · Markdown', exact: true })
  async function openExport(): Promise<void> {
    await more.tap()
    await canvas.getByRole('menuitem', { name: 'Export', exact: true }).tap()
    await expect(markdown).toBeFocused()
  }
  await openExport()
  expect(requests).toEqual([])
  expect(downloads).toBe(0)
  await page.keyboard.press('Escape')
  await expect(options).toHaveCount(0)
  await expect(more).toBeFocused()

  await openExport()
  await markdown.tap()
  await expect(canvas.getByText('Could not export the saved document. Try again.')).toBeVisible()
  expect(requests).toEqual(['seal'])
  expect(downloads).toBe(0)
  refuse = false

  await canvas.getByRole('button', { name: 'Edit Voice', exact: true }).tap()
  await canvas.getByRole('textbox', { name: 'Voice', exact: true }).fill('Whispers the guarded secret')
  await openExport()
  const downloadingMarkdown = page.waitForEvent('download')
  await markdown.tap()
  await expect.poll(() => requests).toEqual(['seal', 'save started'])
  expect(downloads).toBe(0)
  release()
  const md = await downloadingMarkdown
  expect(md.suggestedFilename()).toMatch(/^the-drowned-coast-ondrey-gm-\d{8}\.md$/)
  const text = await readFile(await md.path(), 'utf8')
  expect(text.startsWith('GM ONLY — contains secrets\n')).toBe(true)
  expect(text).toContain('Whispers the guarded secret')
  expect(text).toContain('Version 3')
  expect(requests).toEqual(['seal', 'save started', 'saved', 'seal'])

  await openExport()
  const downloadingJson = page.waitForEvent('download')
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('ArrowDown')
  await expect(options.getByRole('menuitem', { name: 'GM-only JSON', exact: true })).toBeFocused()
  await page.keyboard.press('Enter')
  const json = await downloadingJson
  expect(json.suggestedFilename()).toMatch(/^the-drowned-coast-ondrey-gm-\d{8}\.json$/)
  const payload = JSON.parse(await readFile(await json.path(), 'utf8'))
  expect(payload).toMatchObject({ type: 'npc', version: { number: 3 }, data: { voice: 'Whispers the guarded secret' } })
  expect(payload).not.toHaveProperty('document_id')
  expect(payload).not.toHaveProperty('campaign_id')
  expect(requests).toEqual(['seal', 'save started', 'saved', 'seal', 'seal'])
  await expectDocumentExportMetrics(page, exportMetrics, 'npc', ['gm_markdown', 'gm_json'])
})

test('a phone reviews the pinned player copy and downloads only the confirmed server preview', async ({ page }) => {
  await prepWorkbench(page)
  const exportMetrics = await collectDocumentExportMetrics(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const path = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  const hidden = 'PRIVATE_CURRENT_IDENTITY'
  const pinned = liveFixture(DOCUMENT_ID, ['voice'], { version: 1, stale_text: true })
  const document = DocumentSchema.parse({ ...DOCUMENT, data: { ...DOCUMENT.data, true_identity: hidden } })
  const pinnedText = '# NPC Dossier\n\n## Voice\n\nA steady murmur.\n'
  const currentText = '# NPC Dossier\n\n## Voice\n\nQuiet, clipped, never raised\n'
  const filename = 'the-drowned-coast-npc-dossier-players-20260916.md'
  const calls: PlayerDocumentCopyRequest['source'][] = []
  let seals = 0
  let currentChanged = false
  let releaseObsolete = () => {}
  const obsolete = new Promise<void>((resolve) => { releaseObsolete = resolve })
  let downloads = 0
  page.on('download', () => { downloads += 1 })
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/reveals`,
    (route) => route.fulfill({ json: { schema_version: 1, state: pictureFixture({ table: pinned }) } }))
  await page.route((url) => url.pathname === path, (route) => route.fulfill({ json: document }))
  await page.route((url) => url.pathname === `${path}/seal`, (route) => {
    seals += 1
    return route.fulfill({ json: document })
  })
  await page.route((url) => url.pathname === `${path}/player-copy`, async (route) => {
    expect(seals).toBeGreaterThan(0)
    const { source } = PlayerDocumentCopyRequestSchema.parse(route.request().postDataJSON())
    calls.push(source)
    if (source.kind === 'current' && currentChanged) return route.fulfill({ status: 409, json: {} })
    const order = calls.length
    if (order === 2) {
      await obsolete
      await route.fulfill({ json: {
        schema_version: 1, source: 'current', type: 'npc', version_number: 2,
        filename, markdown: '# Discarded result\n',
      } }).catch(() => { /* The browser may already have canceled the request. */ })
      return
    }
    if (order === 3) return route.fulfill({ status: 503, json: {} })
    return route.fulfill({ json: {
      schema_version: 1, source: source.kind, type: 'npc', version_number: source.kind === 'table' ? 1 : 2,
      filename, markdown: source.kind === 'table' ? pinnedText : currentText,
    } })
  })

  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE, exact: true })
  const more = canvas.getByRole('button', { name: 'More canvas actions', exact: true })
  const dialog = page.getByRole('dialog', { name: 'Player-safe copy', exact: true })
  const preview = dialog.getByRole('region', { name: 'Copy preview', exact: true })
  async function openCopy(): Promise<void> {
    await more.tap()
    await canvas.getByRole('menuitem', { name: 'Export', exact: true }).tap()
    await canvas.getByRole('menuitem', { name: 'Player-safe copy', exact: true }).tap()
    await expect(dialog).toBeFocused()
    await expect(page.locator('.workspace-shell__body')).toHaveAttribute('inert', '')
  }
  await openCopy()
  await expect(dialog.getByRole('radio', { name: 'What the table sees' })).toBeChecked()
  await expect(preview).toContainText('A steady murmur.')
  await expect(preview).toContainText('Version 1')
  await expect(dialog).not.toContainText(hidden)
  expect(calls).toEqual([{ kind: 'table', disclosure_id: pinned.disclosure_id }])
  expect(downloads).toBe(0)

  await dialog.getByRole('radio', { name: 'Current version' }).check()
  await expect(preview).toHaveCount(0)
  await expect(dialog.getByRole('checkbox', { name: 'True identity' })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Preview copy' }).tap()
  await expect.poll(() => calls).toHaveLength(2)
  expect(calls[1]).toMatchObject({ kind: 'current', expected_version: 2, mask: expect.arrayContaining(['name', 'voice']) })
  await dialog.getByRole('checkbox', { name: 'Name', exact: true }).uncheck()
  releaseObsolete()
  await expect(dialog.getByRole('button', { name: 'Download Markdown' })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Preview copy' }).tap()
  await expect(dialog.getByRole('alert')).toHaveText('Could not prepare the copy. Try again.')
  await dialog.getByRole('button', { name: 'Try again' }).tap()
  await expect(preview).toContainText('Quiet, clipped, never raised')
  await expect(preview).toContainText('Version 2')
  await expect(dialog).not.toContainText(hidden)
  await expect(dialog).not.toContainText('Discarded result')
  expect(calls.slice(2)).toEqual(Array(2).fill({ kind: 'current', expected_version: 2, mask: ['voice'] }))
  expect(await page.evaluate(() => window.document.documentElement.scrollWidth)).toBe(320)

  const downloading = page.waitForEvent('download')
  await dialog.getByRole('button', { name: 'Download Markdown' }).tap()
  const download = await downloading
  expect(download.suggestedFilename()).toBe(filename)
  expect(await readFile(await download.path(), 'utf8')).toBe(currentText)
  await expect(dialog).toHaveCount(0)
  await expect(more).toBeFocused()

  currentChanged = true
  await openCopy()
  await dialog.getByRole('radio', { name: 'Current version' }).check()
  await dialog.getByRole('button', { name: 'Preview copy' }).tap()
  await expect(dialog.getByRole('alert')).toContainText('The saved version changed.')
  await expect(dialog.getByRole('button', { name: 'Preview copy' })).toBeDisabled()
  await expect(preview).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(more).toBeFocused()
  expect(downloads).toBe(1)
  await expectDocumentExportMetrics(page, exportMetrics, 'npc', ['player_markdown'])
})

test('a phone prints the pinned handout in a dedicated view and labels a private copy', async ({ page }) => {
  await prepWorkbench(page)
  const exportMetrics = await collectDocumentExportMetrics(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const path = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  const document = DocumentSchema.parse({
    ...DOCUMENT, type: 'handout', data: { name: 'Unreleased orders', body: 'Private next draft', tags: ['PRIVATE_HANDOUT_TAG'] },
    version: { ...DOCUMENT.version, changed_fields: ['body'] },
  })
  const pinned = liveFixture(DOCUMENT_ID, ['name', 'body'], { type: 'handout', version: 1, stale_text: true })
  const printedText = 'The west gate opens at dusk.'
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/reveals`,
    (route) => route.fulfill({ json: { schema_version: 1, state: pictureFixture({ table: pinned }) } }))
  await page.route((url) => url.pathname === path || url.pathname === `${path}/seal`,
    (route) => route.fulfill({ json: document }))
  await page.route((url) => url.pathname === `${path}/player-copy`, (route) => {
    const { source } = PlayerDocumentCopyRequestSchema.parse(route.request().postDataJSON())
    expect(source).toEqual({ kind: 'table', disclosure_id: pinned.disclosure_id })
    return route.fulfill({ json: {
      schema_version: 1, source: 'table', type: 'handout', version_number: 1,
      filename: 'the-drowned-coast-a-posted-notice-players-20260916.md',
      markdown: `# A posted notice\n\n## Text\n\n${printedText}\n`,
    } })
  })

  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: 'Unreleased orders', exact: true })
  const more = canvas.getByRole('button', { name: 'More canvas actions', exact: true })
  const dialog = page.getByRole('dialog', { name: 'Print document' })
  async function openPrint(): Promise<void> {
    await more.tap()
    await canvas.getByRole('menuitem', { name: 'Export', exact: true }).tap()
    await canvas.getByRole('menuitem', { name: 'Print…', exact: true }).tap()
    await expect(dialog).toBeFocused()
    await expect(dialog.getByRole('radio', { name: 'Player-safe copy' })).toBeChecked()
    await expect(dialog.getByRole('button', { name: 'Stop all table sharing' })).toBeVisible()
  }
  await page.evaluate(() => {
    const open = window.open.bind(window)
    let block = true
    window.open = (...args) => {
      if (block) {
        block = false
        return null
      }
      const popup = open(...args)
      // The isolated browser checks the exact print document without showing a native prompt.
      if (popup) popup.print = () => { popup.document.documentElement.dataset.printInvoked = 'true' }
      return popup
    }
  })

  await openPrint()
  const preview = dialog.getByRole('region', { name: 'Copy preview' })
  await expect(preview).toContainText(printedText)
  await expect(dialog).not.toContainText(/Unreleased orders|PRIVATE_HANDOUT_TAG|Private next draft/)
  await expect(dialog.getByRole('radio', { name: 'What the table sees' })).toBeChecked()
  await dialog.getByRole('button', { name: 'Print', exact: true }).tap()
  await expect(dialog.getByRole('alert')).toContainText('The print view could not open.')
  await expect(preview).toContainText(printedText)
  const playerWindow = page.waitForEvent('popup')
  await dialog.getByRole('button', { name: 'Try again', exact: true }).press('Enter')
  const players = await playerWindow
  await expect(players).toHaveTitle('A posted notice')
  await expect(players.locator('html')).toHaveAttribute('data-print-invoked', 'true')
  await expect(players.getByRole('main')).toContainText(printedText)
  await expect(players.locator('body')).not.toContainText(/Unreleased orders|PRIVATE_HANDOUT_TAG|Private next draft|GM ONLY/)
  await expect(players.locator('.workspace-shell')).toHaveCount(0)
  expect(await players.evaluate(() => window.opener === null)).toBe(true)
  await players.close()
  await expect(dialog).toHaveCount(0)
  await expect(more).toBeFocused()

  await openPrint()
  await dialog.getByRole('radio', { name: 'GM copy', exact: true }).check()
  await expect(preview).toContainText('GM ONLY — contains secrets')
  await expect(preview).toContainText('Private next draft')
  const gmWindow = page.waitForEvent('popup')
  await dialog.getByRole('button', { name: 'Print', exact: true }).tap()
  const gm = await gmWindow
  await expect(gm).toHaveTitle('Unreleased orders')
  await expect(gm.locator('html')).toHaveAttribute('data-print-invoked', 'true')
  await expect(gm.locator('thead')).toHaveText('GM ONLY — contains secrets')
  await expect(gm.getByRole('main')).toContainText('PRIVATE_HANDOUT_TAG')
  await expect(gm.locator('.workspace-shell')).toHaveCount(0)
  await gm.emulateMedia({ media: 'print' })
  await expect(gm.getByRole('button', { name: 'Print', exact: true })).toHaveCount(0)
  await gm.close()
  await expect(more).toBeFocused()
  await expectDocumentExportMetrics(page, exportMetrics, 'handout', ['player_print', 'gm_print'])
})

async function checkAssistantEdit(page: Page, scope: 'document' | 'field'): Promise<void> {
  await prepWorkbench(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const campaign = `/campaigns/${CAMPAIGN_ID}`
  const path = `${campaign}/documents/${DOCUMENT_ID}`
  let enabled = false
  let document = DocumentSchema.parse(DOCUMENT)
  let item: TimelineEntry | null = null
  const editRequests: EditRequest[] = []
  const calls: string[] = []
  const created_at = '2026-09-18T12:00:00Z'
  let cancelRequested = false
  let release = () => {}
  const finish = new Promise<void>((resolve) => { release = resolve })
  await page.route((url) => url.pathname === `${campaign}/document-edit-capability`,
    (route) => route.fulfill({ status: enabled ? 204 : 404 }))
  await page.route((url) => url.pathname === `${campaign}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: item === null ? [] : [item],
  } }))
  await page.route((url) => url.pathname === path, (route) => {
    if (route.request().method() === 'PATCH') {
      const patch = route.request().postDataJSON() as FieldPatchRequest
      if (patch.fields.voice !== undefined) {
        calls.push('autosave')
        expect(patch).toMatchObject({ base_write_revision: 4, fields: { voice: 'A quiet warning' } })
      } else {
        expect(scope).toBe('field')
        calls.push('other field saved')
        expect(patch).toMatchObject({ base_write_revision: 5, fields: { wants: 'Find the lost key' } })
      }
      document = { ...document, write_revision: document.write_revision + 1, data: { ...document.data, ...patch.fields } }
    }
    return route.fulfill({ json: document })
  })
  await page.route((url) => url.pathname.startsWith(`${path}/edits/`) && url.pathname.endsWith('/cancel'), (route) => {
    expect(route.request().method()).toBe('POST')
    expect(new URL(route.request().url()).pathname).toBe(`${path}/edits/${editRequests[0].invocation_id}/cancel`)
    cancelRequested = true
    return route.fulfill({ json: {
      schema_version: 1, invocation_id: editRequests[0].invocation_id, document_id: DOCUMENT_ID, status: 'working',
      attempt: 1, cancel_requested: true, created_at, updated_at: created_at, result: null, error: null,
    } })
  })
  await page.route((url) => url.pathname === `${path}/edits`, async (route) => {
    calls.push('edit')
    const request = route.request().postDataJSON() as EditRequest
    editRequests.push(request)
    expect(request).toMatchObject({
      campaign_id: CAMPAIGN_ID, conversation_id: THREAD, document_id: DOCUMENT_ID,
      base_write_revision: 5,
      scope: scope === 'document' ? { kind: 'document' } : { kind: 'field', field: 'voice' },
      instruction: { kind: 'text', text: 'Make her voice urgent' },
    })
    await finish
    const committedRevision = document.write_revision + 1
    const invocation = {
      schema_version: 1, invocation_id: request.invocation_id, document_id: DOCUMENT_ID,
      status: 'done', attempt: 1, cancel_requested: cancelRequested, created_at, updated_at: created_at,
      result: { outcome: 'changed', prose: '', suggestions: [], version_number: 4,
        write_revision: committedRevision, changed_fields: ['voice'] },
      error: null,
    } as const
    item = {
      schema_version: 1, entry_id: ENTRY, entry_kind: 'edit', created_at,
      document: { title: DOCUMENT_TITLE, document_id: DOCUMENT_ID, type: 'npc', library_category: 'npcs' },
      scope: request.scope, instruction: request.instruction, invocation: { ...invocation,
        result: { ...invocation.result, suggestions: [], changed_fields: ['voice'] },
      },
    }
    document = {
      ...document, write_revision: committedRevision, data: { ...document.data, voice: 'Every word is urgent' },
      version: { ...document.version, number: 4, author: 'assistant', changed_fields: ['voice'] },
    }
    return route.fulfill({ json: invocation })
  })
  await page.route('**/chat', (route) => route.fulfill({ json: {
    answer: 'The southern gate is open.', sources: [], answerable: true, mode: 'gm', conversation_id: THREAD,
  } }))

  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE })
  const more = canvas.getByRole('button', { name: 'More canvas actions' })
  const arm = scope === 'document'
    ? canvas.getByRole('menuitem', { name: 'Edit with assistant' })
    : canvas.getByRole('button', { name: 'Edit Voice with assistant', exact: true })
  const armTarget = async () => {
    if (scope === 'document') await more.tap()
    await arm.tap()
  }
  const chat = page.getByRole('button', { name: 'Chat', exact: true })
  const showCanvas = page.getByRole('button', { name: 'Canvas', exact: true })
  const message = page.getByRole('textbox', { name: 'Message', exact: true })
  const send = page.getByRole('button', { name: scope === 'document' ? 'Edit document' : 'Edit field', exact: true })
  await more.tap()
  await expect(canvas.getByRole('menuitem', { name: 'Version history' })).toBeVisible()
  await expect(arm).toHaveCount(0)
  enabled = true
  await page.reload()
  await chat.tap()
  await message.fill('/npc an existing tool brief')
  await showCanvas.tap()
  await armTarget()
  await expect(message).toBeFocused()
  await expect(message).toHaveValue('/npc an existing tool brief')
  await expect(message).toHaveAccessibleDescription('Clear the /command first')
  await expect(page.locator('.gm-composer__message')).toHaveText('Clear the /command first')
  await expect(send).toHaveCount(0)

  await message.fill('Keep this instruction')
  await showCanvas.tap()
  await armTarget()
  await expect(message).toBeFocused()
  await expect(page.locator('.gm-composer__edit-target')).toContainText(
    `Editing ${DOCUMENT_TITLE} · ${scope === 'document' ? 'whole document' : 'Voice'}`,
  )
  await expect(page.getByRole('combobox', { name: 'Message', exact: true })).toHaveCount(0)
  expect((await message.boundingBox())?.width).toBeGreaterThanOrEqual(160)
  await expect(send).toBeInViewport({ ratio: 1 })
  await page.keyboard.press('Escape')
  await expect(send).toHaveCount(0)
  await expect(message).toHaveValue('Keep this instruction')
  expect(calls).toEqual([])

  await showCanvas.tap()
  await armTarget()
  await page.getByRole('group', { name: 'GM tools' }).getByRole('button', { name: 'NPC', exact: true }).tap()
  await expect(message).toHaveValue('/npc Keep this instruction')
  await expect(send).toHaveCount(0)
  await message.fill('')

  await showCanvas.tap()
  await expect(canvas.getByRole('button', { name: 'Edit Tags with assistant', exact: true })).toHaveCount(0)
  await expect(canvas.getByRole('button', { name: 'Edit Portrait with assistant', exact: true })).toHaveCount(0)
  await canvas.getByRole('button', { name: 'Edit Voice', exact: true }).tap()
  await canvas.getByRole('textbox', { name: 'Voice', exact: true }).fill('A quiet warning')
  await armTarget()
  await message.fill('Make her voice urgent')
  await send.tap()
  await expect.poll(() => calls).toEqual(['autosave', 'edit'])
  await expect(page.locator('.assistant-lane__status-text')).toHaveText('Assistant is editing…')
  const editAgain = page.getByRole('button', { name: 'Edit again', exact: true })
  await expect(editAgain).toHaveCount(0)
  await page.getByRole('button', { name: 'Cancel', exact: true }).tap()
  await expect(page.locator('.assistant-lane__status-text')).toHaveText('Cancellation requested.')
  await showCanvas.tap()
  await expect(canvas.getByRole('button', { name: 'Edit Voice', exact: true })).toHaveCount(0)
  await expect(canvas.getByRole('textbox', { name: 'Voice', exact: true })).toHaveCount(0)
  await expect(canvas.getByRole('button', { name: 'Edit Tags' })).toBeVisible()
  if (scope === 'field') {
    const locked = canvas.locator('.gm-field').filter({ has: page.locator('[data-flag="assistant"]') })
    await expect(locked).toHaveCount(1)
    await expect(locked).toContainText('Voice')
    await canvas.getByRole('button', { name: 'Edit Wants with assistant', exact: true }).tap()
    await message.fill('Refine the goal')
    await expect(send).toBeDisabled()
    await expect(message).toHaveAccessibleDescription('Wait for the current document edit to finish.')
    await page.getByRole('button', { name: 'Clear document edit target', exact: true }).tap()
    await showCanvas.tap()
    await canvas.getByRole('button', { name: 'Edit Wants', exact: true }).tap()
    const wants = canvas.getByRole('textbox', { name: 'Wants', exact: true })
    await wants.fill('Find the lost key')
    await wants.press('Control+s')
    await expect.poll(() => calls).toEqual(['autosave', 'edit', 'other field saved'])
  }
  release()
  if (scope === 'field') {
    await expect(canvas.getByRole('textbox', { name: 'Voice', exact: true })).toHaveValue('Every word is urgent')
    await expect(canvas.getByRole('textbox', { name: 'Wants', exact: true })).toHaveValue('Find the lost key')
  } else {
    await expect(canvas.getByText('Every word is urgent', { exact: true })).toBeVisible()
  }
  const highlights = canvas.locator('[data-changed="true"]')
  await expect(highlights).toHaveCount(1)
  await expect(highlights).toContainText('Voice')
  await expect(canvas.getByRole('button', { name: 'Got it' })).toBeVisible()
  await chat.tap()
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
  await expect(send).toHaveCount(0)
  await message.fill('Which gate is open?')
  await page.getByRole('button', { name: 'Send message', exact: true }).tap()
  await expect(page.getByText('The southern gate is open.', { exact: true })).toBeVisible()
  expect(editRequests).toHaveLength(1)
  await page.reload()
  await chat.tap()
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
  await expect(editAgain).toBeVisible()
  await message.fill('/npc an existing tool brief')
  await editAgain.tap()
  await expect(message).toBeFocused()
  await expect(message).toHaveValue('/npc an existing tool brief')
  await expect(message).toHaveAccessibleDescription('Clear the /command first')

  await message.fill('Keep this draft while arming an edit')
  await editAgain.focus()
  await page.keyboard.press('Enter')
  await expect(message).toBeFocused()
  await expect(message).toHaveValue('Keep this draft while arming an edit')
  await expect(page.locator('.gm-composer__edit-target')).toContainText(`Editing ${DOCUMENT_TITLE} · whole document`)
  await expect(page.getByRole('button', { name: 'Edit document', exact: true })).toBeEnabled()
  expect(editRequests).toHaveLength(1)

  await showCanvas.tap()
  await canvas.getByRole('button', { name: 'Back', exact: true }).tap()
  await expect(editAgain).toHaveCount(0)
  await expect(page.locator('.gm-composer__edit-target')).toHaveCount(0)
  await expect(message).toHaveValue('Keep this draft while arming an edit')
}

test('a phone starts an explicit one-shot document edit and records the result', async ({ page }) => {
  await checkAssistantEdit(page, 'document')
})

test('a phone edits only Voice while a manual change to Wants is saved independently', async ({ page }) => {
  await checkAssistantEdit(page, 'field')
})

test('a phone retries a saved selection conflict in place', async ({ page }) => {
  await prepWorkbench(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const id = 'inv_e2eRetryEdit000001'
  const campaign = `/campaigns/${CAMPAIGN_ID}`
  const documentPath = `${campaign}/documents/${DOCUMENT_ID}`
  const editPath = `${documentPath}/edits/${id}`
  const created_at = '2026-09-18T12:00:00Z'
  let document = DocumentSchema.parse(DOCUMENT)
  const failed = {
    schema_version: 1, invocation_id: id, document_id: DOCUMENT_ID, status: 'failed',
    attempt: 1, cancel_requested: false, created_at, updated_at: created_at, result: null,
    error: { code: 'conflict', retryable: true, message: 'The document changed while the assistant was working. Nothing was overwritten.',
      conflict: { write_revision: 4, fields: ['wants'] } },
  } as const
  const working = { ...failed, status: 'working', attempt: 2, error: null } as const
  const done = { ...working, status: 'done', cancel_requested: true, result: {
    outcome: 'changed', prose: '', suggestions: [], version_number: 4, write_revision: 5, changed_fields: ['wants'],
  } } as const
  let invocation: typeof failed | typeof working | typeof done = failed
  let accept = false
  let released = () => {}
  const finish = new Promise<void>((resolve) => { released = resolve })
  const retryBodies: unknown[] = []
  let cancelled = 0
  let newEdits = 0
  await page.route((url) => url.pathname === `${campaign}/document-edit-capability`, (route) => route.fulfill({ status: 204 }))
  await page.route((url) => url.pathname === `${campaign}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((tool) => [tool, null])) }))
  await page.route((url) => url.pathname === documentPath, (route) => route.fulfill({ json: document }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [{
      schema_version: 1, entry_id: ENTRY, entry_kind: 'edit', created_at,
      document: { title: DOCUMENT_TITLE, document_id: DOCUMENT_ID, type: 'npc', library_category: 'npcs' },
      scope: { kind: 'selection', field: 'wants' }, instruction: { kind: 'action', action: 'shorter' }, invocation,
    }],
  } }))
  await page.route((url) => url.pathname === `${documentPath}/edits`, (route) => {
    newEdits += 1
    return route.fulfill({ status: 500, json: {} })
  })
  await page.route((url) => url.pathname === editPath, (route) => route.fulfill({ json: invocation }))
  await page.route((url) => url.pathname === `${editPath}/cancel`, (route) => {
    cancelled += 1
    return route.fulfill({ json: { ...working, cancel_requested: true } })
  })
  await page.route((url) => url.pathname === `${editPath}/retry`, async (route) => {
    retryBodies.push(route.request().postDataJSON())
    if (!accept) return route.fulfill({ status: 409, json: {
      detail: { code: 'conflict', retryable: true, message: 'The selected text has changed. Select it again.' },
    } })
    await finish
    invocation = done
    document = { ...document, data: { ...document.data, wants: 'Find the key in the old tower' }, write_revision: 5,
      version: { ...document.version, number: 4, author: 'assistant', changed_fields: ['wants'] } }
    return route.fulfill({ json: done })
  })

  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const chat = page.getByRole('button', { name: 'Chat', exact: true })
  await chat.tap()
  const message = page.getByRole('textbox', { name: 'Message', exact: true })
  await message.fill('Preserve this ordinary draft')
  const retry = page.getByRole('button', { name: 'Try again', exact: true })
  await retry.tap()
  await expect(page.getByText('The selected text has changed. Select it again.', { exact: true })).toBeVisible()
  await expect(retry).toBeEnabled()
  accept = true
  await retry.focus()
  await page.keyboard.press('Enter')
  await expect(page.locator('.assistant-lane__status-text')).toHaveText('Assistant is editing…')
  const check = page.getByRole('button', { name: 'Check again', exact: true })
  const cancel = page.getByRole('button', { name: 'Cancel', exact: true })
  await expect(page.locator('.assistant-lane__status-text')).toBeInViewport()
  await expect(check).toBeInViewport({ ratio: 1 })
  await expect(cancel).toBeInViewport({ ratio: 1 })
  await check.tap()
  await expect(page.locator('.assistant-lane__status-text')).toHaveText('The retry has not been confirmed yet. Check again.')
  invocation = working
  await cancel.tap()
  await expect(page.locator('.assistant-lane__status-text')).toHaveText('Cancellation requested.')
  released()
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
  await expect(page.locator('.gm-thread__exchange').filter({ hasText: 'Shorten selected text' })).toHaveCount(1)
  await expect(message).toHaveValue('Preserve this ordinary draft')
  const body = { schema_version: 1, conversation_id: THREAD, attempt: 1 }
  expect(retryBodies).toEqual([body, body])
  expect(newEdits).toBe(0)
  expect(cancelled).toBe(1)
  await page.reload()
  await chat.tap()
  await expect(page.getByText('EDIT · v4', { exact: true })).toHaveCount(1)
  await page.getByRole('button', { name: 'Canvas', exact: true }).tap()
  await expect(page.getByText('Find the key in the old tower', { exact: true })).toBeVisible()
})

test('a phone shortens only selected prose and keeps its chat draft', async ({ page }) => {
  await prepWorkbench(page)
  await page.setViewportSize({ width: 320, height: 700 })
  const campaign = `/campaigns/${CAMPAIGN_ID}`
  const path = `${campaign}/documents/${DOCUMENT_ID}`
  const original = '🎲 Keep the gate open tonight.'
  const latest = '🎲 Keep the gate closed tonight.'
  const final = '🎲 Bar the gate tonight.'
  const selected = 'Keep the gate closed'
  let stored = DocumentSchema.parse({ ...DOCUMENT, data: { ...DOCUMENT.data, wants: original, leverage: 'A silver key' } })
  let entry: TimelineEntry | null = null
  let patchCount = 0
  let releasePatch = () => {}
  const saved = new Promise<void>((resolve) => { releasePatch = resolve })
  const requests: EditRequest[] = []
  await page.route((url) => url.pathname === `${campaign}/document-edit-capability`,
    (route) => route.fulfill({ status: 204 }))
  await page.route((url) => url.pathname === `${campaign}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: entry === null ? [] : [entry],
  } }))
  await page.route((url) => url.pathname === path, async (route) => {
    if (route.request().method() === 'PATCH') {
      const patch = route.request().postDataJSON() as FieldPatchRequest
      expect(patch).toMatchObject({ base_write_revision: 4, fields: { leverage: 'A brass key' } })
      patchCount += 1
      await saved
      stored = { ...stored, write_revision: 5, data: { ...stored.data, ...patch.fields, wants: latest } }
    }
    return route.fulfill({ json: stored })
  })
  await page.route((url) => url.pathname === `${path}/edits`, (route) => {
    const request = route.request().postDataJSON() as EditRequest
    requests.push(request)
    expect(request).toMatchObject({
      document_id: DOCUMENT_ID, conversation_id: THREAD, base_write_revision: 5,
      scope: { kind: 'selection', field: 'wants', start: 2, end: 2 + [...selected].length, text: selected },
      instruction: { kind: 'action', action: 'shorter' },
    })
    const created_at = '2026-09-18T12:00:00Z'
    entry = {
      schema_version: 1, entry_id: ENTRY, entry_kind: 'edit', created_at,
      document: { title: DOCUMENT_TITLE, document_id: DOCUMENT_ID, type: 'npc', library_category: 'npcs' },
      scope: { kind: 'selection', field: 'wants' }, instruction: request.instruction,
      invocation: {
        schema_version: 1, invocation_id: request.invocation_id, document_id: DOCUMENT_ID, status: 'done',
        attempt: 1, cancel_requested: false, created_at, updated_at: created_at, error: null,
        result: { outcome: 'changed', prose: '', suggestions: [], version_number: 4, write_revision: 6, changed_fields: ['wants'] },
      },
    }
    stored = {
      ...stored, write_revision: 6, data: { ...stored.data, wants: final },
      version: { ...stored.version, number: 4, author: 'assistant', changed_fields: ['wants'] },
    }
    return route.fulfill({ json: entry.invocation })
  })

  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE })
  const chat = page.getByRole('button', { name: 'Chat', exact: true })
  const showCanvas = page.getByRole('button', { name: 'Canvas', exact: true })
  const message = page.getByRole('textbox', { name: 'Message', exact: true })
  await chat.tap()
  await message.fill('Keep this ordinary chat draft')
  await showCanvas.tap()
  const wants = canvas.getByRole('group', { name: 'Wants', exact: true })
  const toolbar = canvas.getByRole('toolbar', { name: 'Ask the assistant about the selected text in Wants' })
  await expect(wants).toHaveAttribute('data-field-read', 'wants')
  await wants.focus()
  await page.keyboard.press('Control+a')
  await expect(toolbar.getByRole('button', { name: 'Rewrite', exact: true })).toBeVisible()
  await expect(toolbar.getByRole('button', { name: 'Darker', exact: true })).toBeVisible()
  await toolbar.getByRole('button', { name: 'Rewrite', exact: true }).focus()
  await page.keyboard.press('Escape')
  await expect(toolbar).toBeHidden()
  await expect(wants).toBeFocused()
  await wants.evaluate((first) => {
    const last = document.querySelector('[data-field-read="leverage"]')
    const span = document.createRange()
    span.setStart(first.firstChild!, 0)
    span.setEnd(last!.firstChild!, 1)
    const selection = window.getSelection()!
    selection.removeAllRanges()
    selection.addRange(span)
    document.dispatchEvent(new Event('selectionchange'))
  })
  await expect(toolbar).toBeHidden()
  expect(requests).toEqual([])

  const select = (text: string) => wants.evaluate((element, phrase) => {
    const at = element.textContent!.indexOf(phrase)
    if (at < 0) throw new Error('Selected phrase is missing')
    const span = document.createRange()
    span.setStart(element.firstChild!, at)
    span.setEnd(element.firstChild!, at + phrase.length)
    const selection = window.getSelection()!
    selection.removeAllRanges()
    selection.addRange(span)
    document.dispatchEvent(new Event('selectionchange'))
  }, text)

  await canvas.getByRole('button', { name: 'Edit Leverage', exact: true }).tap()
  const leverage = canvas.getByRole('textbox', { name: 'Leverage', exact: true })
  await leverage.fill('A brass key')
  await leverage.press('Control+s')
  await expect.poll(() => patchCount).toBe(1)
  await select('Keep the gate open')
  await toolbar.getByRole('button', { name: 'Shorter', exact: true }).tap()
  releasePatch()
  await expect(canvas.getByText('The selection changed. Select the text again.', { exact: true })).toBeVisible()
  expect(requests).toEqual([])
  await select(selected)
  await toolbar.getByRole('button', { name: 'Shorter', exact: true }).tap()
  await expect(wants).toHaveText(final)
  const changed = canvas.locator('[data-changed="true"]')
  await expect(changed).toHaveCount(1)
  await expect(changed).toContainText('Wants')
  await expect(toolbar).toBeHidden()
  await chat.tap()
  await expect(message).toHaveValue('Keep this ordinary chat draft')
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
  await expect(page.getByText(/Shorten selected text/)).toBeVisible()
  expect(requests).toHaveLength(1)
  await page.reload()
  await chat.tap()
  await expect(page.getByText('EDIT · v4', { exact: true })).toHaveCount(1)
  await expect(page.getByText('EDIT · v4', { exact: true })).toBeVisible()
})

test('a phone keeps the GM draft, runs from Send, and restores the result after reload', async ({ page }) => {
  await prepWorkbench(page)
  const calls: ToolInvocationRequest[] = []
  const invocation = (request: ToolInvocationRequest) => toolInvocation({
    invocation_id: request.invocation_id,
    status: 'done',
    result: documentResult({ document: {
      title: DOCUMENT_TITLE, document_id: DOCUMENT_ID, type: 'npc', library_category: 'npcs',
    } }),
  })
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null,
    items: calls.map((request) => ({
      schema_version: 1, entry_id: ENTRY, entry_kind: 'tool', created_at: '2026-09-18T12:00:00Z',
      brief: request.brief, invocation: invocation(request),
    })),
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`, (route) => route.fulfill({
    json: Object.fromEntries(TOOL_IDS.map((id) => [id, id === 'npc' ? null : 'Unavailable in this test.'])),
  }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-invocations`, (route) => {
    const request = route.request().postDataJSON() as ToolInvocationRequest
    calls.push(request)
    return route.fulfill({ json: invocation(request), headers: { 'X-Workbench-Entry-Id': ENTRY } })
  })

  await page.goto(WORKSPACE)
  const rail = page.getByRole('group', { name: 'GM tools' })
  const more = rail.getByRole('button', { name: 'More', exact: true })
  await more.click()
  await page.getByRole('menuitem', { name: 'Customise rail' }).click()
  const dialog = page.getByRole('dialog', { name: 'Customise rail' })
  await expect(dialog).toBeFocused()
  await expect(page.locator('.workspace-shell__body')).toHaveAttribute('inert', '')
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  await expect(more).toBeFocused()

  await rail.getByRole('button', { name: 'NPC', exact: true }).click()
  const field = page.getByRole('textbox', { name: 'Message' })
  await expect(field).toHaveValue('/npc ')
  await field.fill('/npc the harbour ferryman')
  expect(calls).toEqual([])
  await page.getByRole('button', { name: 'Sage', exact: true }).click()
  await expect(page.getByPlaceholder('Ask…')).toHaveValue('')
  await page.getByRole('button', { name: 'GM', exact: true }).click()
  await expect(field).toHaveValue('/npc the harbour ferryman')
  await page.getByRole('button', { name: 'Run NPC tool' }).click()
  const result = page.locator('.assistant-lane[data-state="done"]')
  await expect(result.getByText(DOCUMENT_TITLE)).toBeVisible()
  expect(calls).toHaveLength(1)
  await page.reload()
  await expect(result.getByText(DOCUMENT_TITLE)).toBeVisible()
  await expect(result).toHaveCount(1)
  await expect(page.getByRole('heading', { name: DOCUMENT_TITLE })).toBeHidden()
  await result.getByRole('button', { name: 'Open in canvas' }).click()
  await expect(page.getByRole('heading', { name: DOCUMENT_TITLE })).toBeVisible()
  expect(calls).toHaveLength(1)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})

async function prepRulesCard(page: Page): Promise<void> {
  await prepWorkbench(page)
  const invocation = toolInvocation({
    tool_id: 'rules', status: 'done', result: cardResult({ tool_id: 'rules', card: TOOL_CARD_FIXTURES.rules }),
  })
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null,
    items: [{ schema_version: 1, entry_kind: 'tool', entry_id: RULES_ENTRY, created_at: invocation.created_at,
      brief: 'Look up cover', invocation }],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
}

test('a phone restores a saved assistant edit and opens its document only on request', async ({ page }) => {
  const createdAt = '2026-09-16T19:35:40Z'
  const stored: Extract<TimelineEntry, { entry_kind: 'edit' }> = {
    schema_version: 1, entry_kind: 'edit', entry_id: 'ent_e2eSavedEdit000000001', created_at: createdAt,
    document: { document_id: DOCUMENT_ID, type: 'npc', title: DOCUMENT_TITLE, library_category: 'npcs' },
    scope: { kind: 'field', field: 'wants' },
    instruction: { kind: 'text', text: 'Make the goal easier to act on.' },
    invocation: {
      schema_version: 1, invocation_id: 'inv_e2eSavedEdit000000001', document_id: DOCUMENT_ID,
      status: 'done', attempt: 1, cancel_requested: false, created_at: createdAt, updated_at: createdAt,
      result: { outcome: 'changed', prose: 'Updated Wants.', version_number: 3, write_revision: 3,
        changed_fields: ['wants'], suggestions: [] },
      error: null,
    },
  }
  await prepWorkbench(page)
  await page.setViewportSize({ width: 320, height: 740 })
  const mutations: string[] = []
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname
    if (path === '/chat' || path.includes('/edits') || path.includes('/tool-invocations')) mutations.push(path)
  })
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  const longTitle = 'Stonehall'.repeat(12)
  const unresolved: typeof stored = {
    ...stored,
    entry_id: 'ent_e2ePendingEdit000000001',
    document: { ...stored.document, title: longTitle },
    invocation: { ...stored.invocation, invocation_id: 'inv_e2ePendingEdit000000001', status: 'working', result: null },
  }
  const statusPath = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}/edits/${unresolved.invocation.invocation_id}`
  await page.route((url) => url.pathname === statusPath, (route) => route.fulfill({ json: {
    ...unresolved.invocation, status: 'done', result: { outcome: 'no_change', prose: '', suggestions: [] },
  } }))
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null,
    items: [stored, unresolved],
  } }))
  await page.goto(WORKSPACE)
  const badge = page.getByText('EDIT · v3')
  await expect(badge).toBeVisible()
  await page.reload()
  await expect(badge).toBeVisible()
  await expect(badge).toHaveCount(1)
  const heading = page.getByRole('heading', { name: DOCUMENT_TITLE })
  await expect(heading).toBeHidden()
  const link = page.getByRole('button', { name: /Open in canvas/ })
  const size = await link.boundingBox()
  expect(size?.height).toBeGreaterThanOrEqual(44)
  const pendingEdit = page.locator('.assistant-lane[data-state="checking"]').filter({ hasText: longTitle })
  await expect(pendingEdit.getByText('No final result has been saved yet.')).toBeVisible()
  expect(await pendingEdit.evaluate((lane) => lane.scrollWidth <= lane.clientWidth)).toBe(true)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  expect(mutations).toEqual([])
  const message = page.getByRole('textbox', { name: 'Message', exact: true })
  await message.fill('Ask about the south gate.')
  await pendingEdit.getByRole('button', { name: 'Check again' }).tap()
  await expect(page.getByText('No changes were needed')).toBeVisible()
  await expect(message).toHaveValue('Ask about the south gate.')
  await expect(heading).toBeHidden()
  await link.focus()
  await expect(link).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(heading).toBeVisible()
  expect(mutations).toEqual([statusPath])
})

test('a hydrated Rules card exposes its numbered sources by touch and keyboard on a phone', async ({ page }) => {
  await prepRulesCard(page)
  await page.goto(WORKSPACE)
  const details = page.locator('.tool-card details').filter({ hasText: '2 sources' })
  const summary = details.locator('summary')
  const references = details.locator('li .source-ref')
  await expect(summary).toHaveText('2 sources')
  await expect(references.first()).toBeHidden()

  for (const opened of [false, true]) {
    const box = await summary.boundingBox()
    if (!box) throw new Error('The Sources disclosure is outside the layout')
    expect(box.height).toBeGreaterThanOrEqual(44)
    await summary.tap({ position: opened ? { x: box.width - 2, y: 2 } : { x: 2, y: box.height - 2 } })
    if (opened) {
      await expect(references.first()).toBeHidden()
    } else {
      await expect(references.first()).toBeVisible()
      await expect(references).toHaveText([/^\[2\] Half cover/, /^\[4\] Attacks/])
    }
  }

  await summary.press('Enter')
  await expect(references.first()).toBeVisible()
  await expect(summary).toBeFocused()
  await expect(summary).toHaveCSS('outline-style', 'solid')
  await summary.press('Space')
  await expect(references.first()).toBeHidden()
  await expect(summary).toBeFocused()
})

test('a hydrated Rules card copies its text and offers a fallback after a clipboard denial', async ({ page }) => {
  await prepRulesCard(page)
  const copies: string[] = []
  await page.exposeFunction('recordCardCopy', (text: string) => { copies.push(text) })
  await page.addInitScript(() => {
    let allowed = true
    Object.defineProperty(navigator, 'clipboard', {
      value: {
        writeText(text: string): Promise<void> {
          if (!allowed) return Promise.reject(new DOMException('Clipboard denied', 'NotAllowedError'))
          allowed = false
          const scope: Window & { recordCardCopy?: (text: string) => Promise<void> } = window
          return scope.recordCardCopy!(text)
        },
      },
    })
  })
  await page.goto(WORKSPACE)
  const copy = page.getByRole('button', { name: 'Copy rules card' })
  const card = page.getByRole('group', { name: 'Rules', exact: true })
  const selection = card.getByRole('textbox', { name: 'Card text' })
  await expect(copy).toBeVisible()
  expect((await copy.boundingBox())?.height).toBeGreaterThanOrEqual(44)
  await copy.tap()
  await expect(card.getByText('Card copied.', { exact: true })).toBeVisible()
  await expect(page.locator('.assistant-lane').getByRole('status')).toHaveText('Card copied.')
  expect(copies).toEqual([
    'Using cover\n\nTake half cover [2].\nCheck the attack [4].\n\n[2] Half cover — Core Rules, p.34\n[4] Attacks — Core Rules, p.37',
  ])

  await copy.press('Enter')
  await expect(selection).toBeFocused()
  await expect(selection).toHaveValue(copies[0])
  await expect(card.getByText('Select the card text and copy it.', { exact: true })).toBeVisible()
  await expect(page.locator('.assistant-lane').getByRole('status')).toHaveText('Select the card text and copy it.')
  expect(await selection.evaluate((field: HTMLTextAreaElement) => [field.selectionStart, field.selectionEnd]))
    .toEqual([0, copies[0].length])
})

test('a phone attaches Rules citations to the open Lore document and keeps the saved draft', async ({ page }) => {
  await prepRulesCard(page)
  let lore = DocumentSchema.parse({
    ...DOCUMENT, type: 'lore', data: { name: 'Tower notes', summary: 'Old notes.' },
  })
  const { citations } = TOOL_CARD_FIXTURES.rules.rules
  const documentPath = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  const writes: string[] = []
  await page.route((url) => url.pathname === documentPath, (route) => {
    if (route.request().method() === 'PATCH') {
      const patch = route.request().postDataJSON() as FieldPatchRequest
      lore = { ...lore, data: { ...lore.data, ...patch.fields }, write_revision: lore.write_revision + 1 }
      writes.push('draft')
    }
    return route.fulfill({ json: lore })
  })
  await page.route((url) => url.pathname === `${documentPath}/bibliography`, (route) => {
    expect(route.request().postDataJSON()).toEqual({
      schema_version: 1, conversation_id: THREAD, entry_id: RULES_ENTRY, base_write_revision: 5,
    })
    lore = { ...lore, write_revision: 6, bibliography: citations.map(({ n, source }) => ({
      n, book: source.book, chapter: source.chapter, section: source.section, page: source.page,
    })) }
    writes.push('citations')
    return route.fulfill({ json: lore })
  })
  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: 'Tower notes' })
  await canvas.getByRole('button', { name: 'Edit Summary' }).tap()
  await canvas.getByRole('textbox', { name: 'Summary', exact: true }).fill('The draft is saved.')
  await page.getByRole('button', { name: 'Chat', exact: true }).tap()
  await expect(page.getByText('To Tower notes', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Attach citations', exact: true }).tap()
  await expect(page.getByText('Citations attached to Lore.', { exact: true }).first()).toBeVisible()
  await expect(page.getByRole('button', { name: 'Replace citations' })).toBeVisible()
  expect(writes).toEqual(['draft', 'citations'])
  await page.getByRole('button', { name: 'Canvas', exact: true }).tap()
  await expect(canvas.getByText('The draft is saved.')).toBeVisible()
  const footer = canvas.locator('.gm-document__sources')
  await footer.getByText('2 sources', { exact: true }).tap()
  await expect(footer.locator('li')).toHaveText([
    '[2] Combat — Core Rules, p.34', '[4] Combat — Core Rules, p.37',
  ])
  await expect(footer.locator('blockquote, a')).toHaveCount(0)
  await page.reload()
  await canvas.locator('.gm-document__sources summary').tap()
  await expect(footer.locator('li')).toHaveCount(2)
})

test('a hydrated monster card saves without replacing the canvas and opens on a second press', async ({ page }) => {
  await prepWorkbench(page)
  const invocation = toolInvocation({ tool_id: 'monster', status: 'done', result: cardResult() })
  const entryId = 'ent_e2eWorkbenchMonster000001'
  const statBlockId = 'doc_e2ePromotedStatBlock000001'
  const called: string[] = []
  const saved = {
    schema_version: 1, document_id: statBlockId, campaign_id: CAMPAIGN_ID, type: 'statblock', type_version: 1,
    data: { name: 'Drowned Thing', ac: 14, hp: 42 }, write_revision: 1, archived: false,
    created_at: invocation.created_at, updated_at: invocation.updated_at, version: {
      number: 1, author: 'assistant', summary: '', created_at: invocation.created_at,
      sealed: false, changed_fields: ['name', 'ac', 'hp'], restored_from: null,
    },
  }
  const savePath = `/campaigns/${CAMPAIGN_ID}/conversations/${THREAD}/timeline/${entryId}/promote`
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null,
    items: [{
      schema_version: 1, entry_id: entryId, entry_kind: 'tool',
      created_at: invocation.created_at, brief: 'A guard for the shrine', invocation,
    }],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === savePath, (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({})
    called.push(savePath)
    return route.fulfill({ json: saved })
  })
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/documents/${statBlockId}`,
    (route) => route.fulfill({ json: saved }))
  await page.goto(WORKSPACE)
  const save = page.getByRole('button', { name: 'Save to Bestiary' })
  await expect(save).toBeVisible()
  expect(called).toEqual([])
  await save.press('Enter')
  const open = page.getByRole('button', { name: 'Open in Bestiary' })
  await expect(open).toBeFocused()
  await expect(page).not.toHaveURL(/document=/)
  await open.click()
  await expect(page.getByRole('heading', { name: 'Drowned Thing', level: 2 })).toBeVisible()
  await expect(page).toHaveURL(new RegExp(`document=${statBlockId}`))
  expect(called).toEqual([savePath])
})

test('phone autosave keeps new typing and resolves two-tab conflicts before switching channels', async ({ page }) => {
  await prepWorkbench(page)
  const requests: FieldPatchRequest[] = []
  let server = DOCUMENT
  let firstWrite: () => void = () => {}
  const firstWriteReady = new Promise<void>((resolve) => { firstWrite = resolve })
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`, async (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: server })
    expect(route.request().method()).toBe('PATCH')
    const patch = route.request().postDataJSON() as FieldPatchRequest
    requests.push(patch)
    if (requests.length === 1) await firstWriteReady
    if (patch.base_write_revision < server.write_revision) {
      return route.fulfill({ status: 409, json: { detail: {
        code: 'conflict', message: 'This document changed elsewhere', retryable: false,
        conflict: { write_revision: server.write_revision, fields: ['voice'] },
      } } })
    }
    server = { ...server, write_revision: server.write_revision + 1, data: { ...server.data, ...patch.fields } }
    return route.fulfill({ json: server })
  })
  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE })
  const edit = canvas.getByRole('button', { name: 'Edit Voice' })
  const input = canvas.getByRole('textbox', { name: 'Voice', exact: true })
  await edit.click()
  await input.fill('Low and quick')
  await expect.poll(() => requests.length).toBe(1)
  expect(requests[0]).toMatchObject({ base_write_revision: 4, fields: { voice: 'Low and quick' } })
  await input.fill('Low and steady')
  await input.press('Control+s')
  expect(requests).toHaveLength(1)
  firstWrite()
  await expect.poll(() => requests.length).toBe(2)
  expect(requests[1]).toMatchObject({ base_write_revision: 5, fields: { voice: 'Low and steady' } })
  await expect(input).toHaveValue('Low and steady')
  await expect(canvas.getByText('Saved', { exact: true })).toBeVisible()

  server = { ...server, write_revision: 7, data: { ...server.data, voice: 'Clear and even' } }
  await input.fill('A gravelly whisper')
  await input.press('Control+s')
  const conflict = canvas.getByRole('group', { name: 'Voice changed elsewhere' })
  await expect(conflict.getByText('A gravelly whisper')).toBeVisible()
  await expect(conflict.getByText('Clear and even')).toBeVisible()
  await page.getByRole('button', { name: 'Sage', exact: true }).click()
  const guard = page.getByRole('dialog', { name: /unsaved changes/i })
  await expect(guard.getByRole('button', { name: 'Keep editing' })).toBeFocused()
  await guard.getByRole('button', { name: 'Keep editing' }).click()
  await expect(input).toHaveValue('A gravelly whisper')
  await page.getByRole('button', { name: 'Sage', exact: true }).click()
  await guard.getByRole('button', { name: 'Switch anyway' }).click()
  await expect(canvas).toBeHidden()
  await page.getByRole('button', { name: 'Spell', exact: true }).click()
  await page.getByRole('button', { name: 'GM', exact: true }).click()
  await expect(conflict).toBeVisible()
  await expect(input).toHaveValue('A gravelly whisper')
  expect(requests).toHaveLength(3)
  await conflict.getByRole('button', { name: 'Keep mine' }).click()
  await expect(conflict).toBeHidden()
  expect(requests[3]).toMatchObject({ base_write_revision: 7, fields: { voice: 'A gravelly whisper' } })
  await expect.poll(() => server.data.voice).toBe('A gravelly whisper')
  await expect(requests).toHaveLength(4)

  server = { ...server, write_revision: 9, data: { ...server.data, voice: 'The latest voice' } }
  await expect(edit).toBeVisible()
  await edit.click()
  await input.fill('A draft to abandon')
  await input.press('Control+s')
  await conflict.getByRole('button', { name: 'Use latest' }).click()
  await expect(canvas.getByText('The latest voice', { exact: true })).toBeVisible()
  expect(requests).toHaveLength(5)

  await page.getByRole('button', { name: 'Sage', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Sage', exact: true })).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: 'Spell', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Spell', exact: true })).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: 'GM', exact: true }).click()
  await expect(canvas.getByText('The latest voice', { exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})

test('history restore on a phone flushes drafts and appends a new version', async ({ page }) => {
  await prepWorkbench(page)
  const documentPath = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  const writes: string[] = []
  let server = { ...DOCUMENT, version: DocumentVersionSchema.parse(DOCUMENT.version) }
  let history = DocumentHistoryPageSchema.parse(HISTORY)
  let patchesFail = true
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === documentPath, (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: server })
    const patch = route.request().postDataJSON() as FieldPatchRequest
    expect(patch).toMatchObject({ base_write_revision: 4, fields: { voice: 'Voice to preserve in history' } })
    writes.push('patch')
    if (patchesFail) return route.fulfill({ status: 503, json: {} })
    server = { ...server, write_revision: 5, data: { ...server.data, ...patch.fields } }
    return route.fulfill({ json: server })
  })
  await page.route((url) => url.pathname === `${documentPath}/versions`, (route) => route.fulfill({ json: history }))
  await page.route((url) => url.pathname === `${documentPath}/restore`, (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({ schema_version: 1, version_number: 1 })
    writes.push('restore')
    if (writes.filter((write) => write === 'restore').length === 1) return route.fulfill({ status: 503, json: {} })
    const version = { ...server.version, number: 3, restored_from: 1, changed_fields: ['voice'] }
    server = { ...server, write_revision: 6, version, data: { ...server.data, voice: 'The first voice' } }
    history = { ...history, items: [version, ...history.items] }
    return route.fulfill({ json: server })
  })

  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE })
  await canvas.getByRole('button', { name: 'More canvas actions' }).click()
  await canvas.getByRole('menuitem', { name: 'Version history' }).click()
  const versions = canvas.getByRole('region', { name: 'Version history' })
  const restore = versions.getByRole('button', { name: 'Restore v1', exact: true })
  await expect(restore).toBeVisible()
  await canvas.getByRole('button', { name: 'Edit Voice' }).click()
  const voice = canvas.getByRole('textbox', { name: 'Voice', exact: true })
  await voice.fill('Voice to preserve in history')
  await restore.tap()
  const guard = page.getByRole('dialog', { name: /unsaved changes/i })
  await expect(guard).toBeVisible()
  expect(writes).toContain('patch')
  expect(writes).not.toContain('restore')
  patchesFail = false
  await guard.getByRole('button', { name: 'Try saving again' }).click()
  await expect(versions.getByRole('alert')).toHaveText("Couldn't restore v1. Select Restore v1 to try again.")
  expect(server.data.voice).toBe('Voice to preserve in history')
  expect(writes.slice(-2)).toEqual(['patch', 'restore'])

  await restore.click()
  await expect(versions.getByText('Restored from v1')).toBeVisible()
  await expect(versions.getByRole('button', { name: 'Restore v2' })).toBeVisible()
  await expect(canvas.getByText('The first voice', { exact: true })).toBeVisible()
  await expect(canvas.getByRole('heading', { name: DOCUMENT_TITLE })).toBeFocused()
  await expect(versions.getByRole('alert')).toBeHidden()

  const highlighted = canvas.locator('[data-changed="true"]')
  await expect(highlighted).toHaveCount(1)
  await expect(highlighted).toContainText('Voice')
  const acknowledge = canvas.getByRole('button', { name: 'Got it', exact: true })
  await expect(acknowledge).toBeVisible()
  expect((await acknowledge.boundingBox())?.height).toBeGreaterThanOrEqual(44)
  await page.route('**/chat', (route) => route.fulfill({ json: {
    answer: 'The southern gate is open.', sources: [], answerable: true, mode: 'gm', conversation_id: THREAD,
  } }))
  await page.getByRole('button', { name: 'Chat', exact: true }).tap()
  await page.getByRole('textbox', { name: 'Message', exact: true }).fill('Which gate is open?')
  await page.getByRole('button', { name: 'Send message', exact: true }).tap()
  await expect(page.getByText('The southern gate is open.', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Canvas', exact: true }).tap()
  await expect(highlighted).toHaveCount(1)
  await acknowledge.focus()
  await page.keyboard.press('Enter')
  await expect(acknowledge).toBeHidden()
  await expect(highlighted).toHaveCount(0)
  await expect(canvas.getByRole('heading', { name: DOCUMENT_TITLE })).toBeFocused()
  await page.reload()
  await expect(canvas.getByText('The first voice', { exact: true })).toBeVisible()
  await expect(highlighted).toHaveCount(0)
})

test('a phone retries a portrait upload without reserving a second asset', async ({ page }) => {
  await prepWorkbench(page)
  const collection = `/campaigns/${CAMPAIGN_ID}/assets`
  const documentPath = `/campaigns/${CAMPAIGN_ID}/documents/${DOCUMENT_ID}`
  const assetId = 'ast_e2ePortraitAsset0000000001'
  const abandonedId = 'ast_e2ePortraitAbandoned000001'
  const uploadPath = `${collection}/${assetId}/bytes`
  const description = 'A traveller wearing a sea-green cloak'
  const image = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR42mP8/x8AAwMCAO+/T1sAAAAASUVORK5CYII=',
    'base64',
  )
  const commands: string[] = []
  const order: string[] = []
  const discarded: string[] = []
  const uploads: Buffer[] = []
  await page.exposeFunction('recordPortraitBytes', (bytes: number[]) => { uploads.push(Buffer.from(bytes)) })
  // WebKit's network interceptor doesn't expose file blobs. Read the outgoing
  // request body in the browser before forwarding the original fetch.
  await page.addInitScript((path) => {
    const fetchOriginal = window.fetch.bind(window)
    const capture = (window as typeof window & {
      recordPortraitBytes: (bytes: number[]) => Promise<void>
    }).recordPortraitBytes
    window.fetch = async (input, init) => {
      if (typeof input === 'string' && input === path && init?.method === 'PUT') {
        const request = new Request(new URL(path, window.location.href), init)
        await capture(Array.from(new Uint8Array(await request.arrayBuffer())))
      }
      return fetchOriginal(input, init)
    }
  }, uploadPath)
  let server = { ...DOCUMENT, data: { ...DOCUMENT.data, portrait: undefined as AssetRef | undefined } }
  const asset = {
    schema_version: 1, asset_id: assetId, campaign_id: CAMPAIGN_ID, kind: 'image',
    state: 'uploading', media_type: 'image/png', size_bytes: image.length,
    width: null, height: null, duration_ms: null, alt: description, failure: null,
    created_at: DOCUMENT.created_at, updated_at: DOCUMENT.created_at,
  }
  await page.route((url) => url.pathname === `/conversations/${THREAD}/timeline`, (route) => route.fulfill({ json: {
    schema_version: 1, conversation_id: THREAD, next_cursor: null, items: [],
  } }))
  await page.route((url) => url.pathname === `/campaigns/${CAMPAIGN_ID}/tool-availability`,
    (route) => route.fulfill({ json: Object.fromEntries(TOOL_IDS.map((id) => [id, null])) }))
  await page.route((url) => url.pathname === `${collection}/upload-capability`,
    (route) => route.fulfill({ status: 204 }))
  await page.route((url) => url.pathname === `${collection}/attachment-intents`, (route) => {
    expect(route.request().method()).toBe('POST')
    const request = route.request().postDataJSON()
    expect(request).toMatchObject({ kind: 'image', media_type: 'image/png', alt: description, size_bytes: image.length })
    expect(JSON.stringify(request)).not.toContain('personal-photo.png')
    commands.push(request.command_id)
    order.push('reserve')
    return route.fulfill({ status: 201, json: commands.length <= 2 ? asset : { ...asset, asset_id: abandonedId } })
  })
  await page.route((url) => url.pathname === uploadPath, (route) => {
    expect(route.request().method()).toBe('PUT')
    expect(route.request().headers()['content-type']).toBe('image/png')
    order.push('upload')
    if (commands.length === 1) return route.fulfill({ status: 503, json: {} })
    return route.fulfill({ json: { ...asset, state: 'ready', width: 1, height: 1 } })
  })
  await page.route((url) => url.pathname === `${collection}/${assetId}` && url.search === '?rendition=thumb',
    (route) => route.fulfill({ body: image, contentType: 'image/png' }))
  await page.route((url) => url.pathname === `${collection}/${abandonedId}/bytes`,
    (route) => route.fulfill({ status: 503, json: {} }))
  await page.route((url) => url.pathname === `${collection}/${abandonedId}/attachment-intent`, (route) => {
    expect(route.request().method()).toBe('DELETE')
    discarded.push(abandonedId)
    return route.fulfill({ status: 204 })
  })
  await page.route((url) => url.pathname === documentPath, (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: server })
    const patch = route.request().postDataJSON() as FieldPatchRequest
    const portrait = { asset_id: assetId, media_type: 'image', width: 1, height: 1, alt: description } as const
    expect(patch).toMatchObject({ base_write_revision: 4, fields: { portrait } })
    order.push('attach')
    server = { ...server, write_revision: 5, data: { ...server.data, portrait } }
    return route.fulfill({ json: server })
  })
  await page.goto(`${WORKSPACE}&document=${DOCUMENT_ID}`)
  const canvas = page.getByRole('region', { name: DOCUMENT_TITLE })
  await canvas.getByRole('button', { name: 'Attach portrait' }).click()
  const form = canvas.getByRole('form', { name: 'Portrait upload' })
  await form.getByLabel('Image file').setInputFiles({ name: 'personal-photo.png', mimeType: 'image/png', buffer: image })
  await form.getByLabel('Image description').fill(description)
  expect(order).toEqual([])
  await form.getByRole('button', { name: 'Upload portrait' }).click()
  await expect(form.getByRole('alert')).toHaveText('The portrait could not be uploaded. Try again.')
  await expect(canvas.getByRole('img', { name: description })).toBeHidden()
  await form.getByRole('button', { name: 'Upload portrait' }).click()
  await expect(canvas.getByRole('img', { name: description })).toBeVisible()
  await expect.poll(() => canvas.getByRole('img', { name: description }).evaluate((node: HTMLImageElement) => node.naturalWidth)).toBe(1)
  await expect(canvas.getByRole('button', { name: 'Replace portrait' })).toBeFocused()
  expect(order).toEqual(['reserve', 'upload', 'reserve', 'upload', 'attach'])
  expect(uploads).toEqual([image, image])
  expect(commands).toHaveLength(2)
  expect(commands[1]).toEqual(commands[0])

  await canvas.getByRole('button', { name: 'Replace portrait' }).click()
  await form.getByLabel('Image file').setInputFiles({ name: 'personal-photo.png', mimeType: 'image/png', buffer: image })
  await form.getByLabel('Image description').fill(description)
  await form.getByRole('button', { name: 'Upload portrait' }).click()
  await expect(form.getByRole('alert')).toBeVisible()
  await form.getByRole('button', { name: 'Cancel upload' }).click()
  await expect.poll(() => discarded).toEqual([abandonedId])
  expect(commands[2]).not.toBe(commands[0])
  expect(order.filter((step) => step === 'attach')).toHaveLength(1)
  await expect(canvas.getByRole('img', { name: description })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})
