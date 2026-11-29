import { expect, test } from '@playwright/test'
import { PlayerDocumentCopySchema } from '../src/gm/contracts'

const publicTitle = 'Greywatch ferry notice'
const publicText = 'The ferry leaves the west landing at dusk. Bring a lantern.'
const privateTitle = 'Greywatch sealed orders'
const privateText = 'Hide the patrol ledger under the old bridge.'
const privateFields = /Greywatch sealed orders|Hide the patrol ledger|PRIVATE-PRINT-CANARY/

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing local print fixture ${name}`)
  return value
}

test('mobile player-safe print matches the pinned handout on another table service', async ({ browser, page }, info) => {
  const write = fixture('PLAYER_URL')
  const read = fixture('SCREEN_URL')
  const campaign = fixture('PRINT_CAMPAIGN')
  const documentId = fixture('PRINT_DOCUMENT')
  const copyPath = `/campaigns/${campaign}/documents/${documentId}/player-copy`
  await page.setViewportSize({ width: 320, height: 700 })
  await page.context().addCookies([{ name: 'gga_session', value: fixture('PRINT_OWNER_COOKIE'), url: write + '/' }])
  await page.addInitScript(() => {
    const open = window.open.bind(window)
    window.open = (...args) => {
      const popup = open(...args)
      // The browser still creates its dedicated document. Suppress the native dialog.
      if (popup) popup.print = () => { popup.document.documentElement.dataset.printInvoked = 'true' }
      return popup
    }
  })
  const player = await browser.newPage({ viewport: { width: 320, height: 700 }, isMobile: true, hasTouch: true })
  try {
    await player.context().addCookies([{ name: 'gga_session', value: fixture('PLAYER_COOKIE'), url: read + '/' }])
    await player.goto(`${read}/table?campaign_id=${campaign}`)
    const projection = player.locator('#table-projections')
    await expect(projection.getByRole('heading')).toHaveText(['Shared with the table', publicTitle, 'Text'])
    await expect(projection.getByRole('heading', { name: publicTitle, level: 3, exact: true })).toBeVisible()
    await expect(projection.getByRole('heading', { name: 'Text', level: 4, exact: true })).toBeVisible()
    await expect(projection.getByText(publicText, { exact: true })).toBeVisible()
    await expect(projection).not.toContainText(privateFields)
    await player.screenshot({ path: info.outputPath('live-player-handout.png'), animations: 'disabled', scale: 'css' })

    await page.goto(`${write}/workspace#campaign=${campaign}&document=${documentId}`)
    const canvas = page.getByRole('region', { name: privateTitle, exact: true })
    await expect(canvas).toContainText(privateText)
    const more = canvas.getByRole('button', { name: 'More canvas actions', exact: true })
    const response = page.waitForResponse(reply =>
      reply.request().method() === 'POST' && new URL(reply.url()).pathname === copyPath)
    await more.tap()
    await canvas.getByRole('menuitem', { name: 'Export', exact: true }).tap()
    await canvas.getByRole('menuitem', { name: 'Print…', exact: true }).tap()
    const dialog = page.getByRole('dialog', { name: 'Print document', exact: true })
    await expect(dialog).toBeFocused()
    await expect(dialog.getByRole('radio', { name: 'Player-safe copy', exact: true })).toBeChecked()
    await expect(dialog.getByRole('radio', { name: 'What the table sees', exact: true })).toBeChecked()
    const exported = await response
    expect(exported.status()).toBe(200)
    expect(PlayerDocumentCopySchema.parse(await exported.json())).toMatchObject({
      source: 'table', type: 'handout', version_number: 1,
      markdown: `# ${publicTitle}\n\n## Text\n\n${publicText.replaceAll('.', '\\.')}\n`,
    })
    expect(await exported.text() + JSON.stringify(await exported.allHeaders())).not.toMatch(privateFields)
    await expect(dialog.getByRole('region', { name: 'Copy preview' })).toContainText(publicText)
    await expect(dialog).not.toContainText(privateFields)
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320)

    const popup = page.waitForEvent('popup')
    await dialog.getByRole('button', { name: 'Print', exact: true }).tap()
    const printed = await popup
    try {
      await expect(printed).toHaveTitle(publicTitle)
      await expect(printed.locator('html')).toHaveAttribute('data-print-invoked', 'true')
      await expect(printed.getByRole('main').getByText(publicText, { exact: true })).toBeVisible()
      expect(await printed.content()).not.toMatch(privateFields)
      await expect(printed.locator('.workspace-shell')).toHaveCount(0)
      expect(await printed.evaluate(() => window.opener === null)).toBe(true)
      await printed.emulateMedia({ media: 'print' })
      await expect(printed.getByRole('button', { name: 'Print', exact: true })).toBeHidden()
      await printed.screenshot({ path: info.outputPath('player-print-handout.png'), animations: 'disabled', scale: 'css' })
    } finally {
      await printed.close()
    }
    await expect(dialog).toHaveCount(0)
    await expect(more).toBeFocused()
  } finally {
    await player.close()
  }
})
