import { expect, test } from '@playwright/test'
import { DOCUMENT_TYPE_IDS, PlayerDocumentCopySchema, type DocumentTypeId } from '../src/gm/contracts'

interface PrintCase {
  campaign: string
  document: string
  session: string
  disclosure: string
  ownerCookie: string
  title: string
  fieldLabel: string
  visible: string[]
  privateTitle: string
  privateText: string
  maskedText: string
}

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing local print fixture ${name}`)
  return value
}

for (const type of DOCUMENT_TYPE_IDS) {
  test(`mobile player-safe ${type} print matches its pinned table projection`, async ({ browser, page }, info) => {
    const cases = JSON.parse(fixture('PRINT_CASES')) as Partial<Record<DocumentTypeId, PrintCase>>
    const data = cases[type]
    if (!data) throw new Error(`Missing print case for ${type}`)
    const { campaign, document: documentId, title, fieldLabel, visible, privateTitle, privateText, maskedText } = data
    const withheld = [privateTitle, privateText, maskedText, campaign, documentId, data.session, data.disclosure]
    const expectPublic = (html: string) => {
      for (const value of withheld) expect(html).not.toContain(value)
    }

    const write = fixture('PLAYER_URL')
    const read = fixture('SCREEN_URL')
    const copyPath = `/campaigns/${campaign}/documents/${documentId}/player-copy`
    await page.setViewportSize({ width: 320, height: 700 })
    await page.context().addCookies([{ name: 'gga_session', value: data.ownerCookie, url: write + '/' }])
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
      // Activate this document within the headless browser before starting its live reads.
      await player.bringToFront()
      await player.goto(`${read}/table?campaign_id=${campaign}`)
      const projection = player.locator('#table-projections')
      await expect(projection.getByRole('heading')).toHaveText(['Shared with the table', title, fieldLabel])
      await expect(projection.getByRole('heading', { name: title, level: 3, exact: true })).toBeVisible()
      const field = projection.locator('section').filter({
        has: player.getByRole('heading', { name: fieldLabel, level: 4, exact: true }),
      })
      await expect(field.getByRole('paragraph')).toHaveText(visible.join(' '), { useInnerText: true })
      expectPublic(await projection.innerHTML())
      await player.screenshot({ path: info.outputPath(`live-player-${type}.png`), animations: 'disabled', scale: 'css' })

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
        source: 'table', type, version_number: 1,
      })
      expectPublic(await exported.text() + JSON.stringify(await exported.allHeaders()))
      const preview = dialog.getByRole('region', { name: 'Copy preview' })
      await expect(preview.getByRole('heading', { name: title, level: 1, exact: true })).toBeVisible()
      await expect(preview.getByRole('heading', { level: 2 })).toHaveText([fieldLabel])
      for (const text of visible) await expect(preview.getByText(text, { exact: true })).toBeVisible()
      expectPublic(await dialog.innerHTML())
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320)

      const popup = page.waitForEvent('popup')
      await dialog.getByRole('button', { name: 'Print', exact: true }).tap()
      const printed = await popup
      try {
        await printed.setViewportSize({ width: 320, height: 700 })
        await expect(printed).toHaveTitle(title)
        await expect(printed.locator('html')).toHaveAttribute('data-print-invoked', 'true')
        const copy = printed.getByRole('main')
        await expect(copy.getByRole('heading', { name: title, level: 1, exact: true })).toBeVisible()
        await expect(copy.getByRole('heading', { level: 2 })).toHaveText([fieldLabel])
        for (const text of visible) await expect(copy.getByText(text, { exact: true })).toBeVisible()
        expectPublic(await printed.content())
        await expect(printed.locator('.workspace-shell')).toHaveCount(0)
        expect(await printed.evaluate(() => window.opener === null)).toBe(true)
        expect(await printed.evaluate(() => document.documentElement.scrollWidth)).toBe(320)
        await printed.screenshot({ path: info.outputPath(`player-print-${type}.png`), animations: 'disabled', scale: 'css' })
        await printed.emulateMedia({ media: 'print' })
        await expect(printed.getByRole('button', { name: 'Print', exact: true })).toBeHidden()
      } finally {
        await printed.close()
      }
      await expect(dialog).toHaveCount(0)
      await expect(more).toBeFocused()
    } finally {
      await player.close()
    }
  })
}
