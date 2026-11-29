/**
 * A player signs in on a phone (agent-forge-harness-0rn; owner decision D-1:
 * every player signs in on a phone at the table).
 *
 * The whole path at 390x844 against the real stack: sign in, enter the
 * workspace, open the navigation drawer, start a conversation from it, and
 * send a message — with no page-level horizontal scroll at any step. Every
 * name uses `exact: true`: Playwright's `name` is a substring match, and
 * conversation buttons are titled by the user's own prompts.
 *
 * The phone settings also apply when this spec runs in the desktop project.
 */

import type { Locator, Page } from '@playwright/test'
import { expect, signIn, test } from './fixtures'

const PHONE = { width: 390, height: 844 }

test.use({ viewport: PHONE, isMobile: true, hasTouch: true })

async function expectNoPageOverflow(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => {
    const root = document.documentElement
    return root.scrollWidth - root.clientWidth
  })
  expect(overflow).toBeLessThanOrEqual(0)
}

/** The workspace's clipping boxes, outermost first — same list as
 * `.storybook/viewports.ts`'s `expectWorkspaceFits`. */
const WORKSPACE_CLIPS = ['.workspace-shell', '.workspace-shell__body', '.workspace-shell__main'] as const

/**
 * The workspace fits the viewport, measured where `expectNoPageOverflow`
 * cannot see: `.workspace-shell`, `.workspace-shell__body` and
 * `.workspace-shell__main` are all `overflow: hidden` (WorkspaceShell.css), so
 * anything too wide inside them is clipped before it ever reaches
 * `documentElement.scrollWidth`. Mirrors the Storybook canary
 * (`.storybook/viewports.ts`), against the real stack rather than a story.
 *
 * Each clipping box clips nothing (`scrollWidth` never exceeds `clientWidth`),
 * and the composer, its box and "Send message" sit fully inside the phone
 * viewport — checked whether the drawer is open or closed, since the drawer
 * is a `position: fixed` sibling that could still widen an ancestor's
 * scrollable area.
 */
async function expectWorkspaceFits(page: Page): Promise<void> {
  const clipped = await page.evaluate((selectors: readonly string[]) =>
    selectors.map((selector) => {
      const box = document.querySelector(selector)
      if (box === null) throw new Error(`no ${selector}`)
      return { selector, clipped: box.scrollWidth - box.clientWidth }
    }),
  WORKSPACE_CLIPS)
  expect(clipped).toEqual(WORKSPACE_CLIPS.map((selector) => ({ selector, clipped: 0 })))

  const viewport = page.viewportSize()
  const viewportWidth = viewport === null ? PHONE.width : viewport.width
  const controls: ReadonlyArray<readonly [string, Locator]> = [
    ['composer box', page.locator('.chat-pane__composer')],
    ['composer', page.getByPlaceholder('Ask…')],
    ['Send message', page.getByRole('button', { name: 'Send message', exact: true })],
  ]
  const offScreen: Array<{ name: string; pastLeft: number; pastRight: number }> = []
  for (const [name, locator] of controls) {
    const box = await locator.boundingBox()
    if (box === null) throw new Error(`${name} has no box`)
    offScreen.push({
      name,
      pastLeft: Math.max(0, -box.x),
      pastRight: Math.max(0, box.x + box.width - viewportWidth),
    })
  }
  expect(offScreen).toEqual(controls.map(([name]) => ({ name, pastLeft: 0, pastRight: 0 })))
}

test('a player signs in and asks a question on a 390px phone', async ({ page, accounts }) => {
  const prompt = 'Can I cast a cantrip as a bonus action?'

  await page.goto('/')
  await expectNoPageOverflow(page)
  await signIn(page, accounts[0])
  await expectNoPageOverflow(page)

  await page.getByRole('button', { name: 'Sage', exact: true }).click()

  // Narrow layout: the sidebar is a drawer behind the TopBar's menu button.
  const menu = page.getByRole('button', { name: 'Open navigation', exact: true })
  await expect(menu).toBeVisible()
  await expect(page.getByRole('button', { name: 'New conversation', exact: true })).toBeHidden()

  // Closed: expectNoPageOverflow above only sees the document; the workspace's
  // own clipping boxes (overflow: hidden) need their own check.
  await expectWorkspaceFits(page)

  await menu.click()
  const drawer = page.getByRole('dialog', { name: 'Navigation', exact: true })
  await expect(drawer).toBeVisible()

  // Open: the drawer is a `position: fixed` sibling of `.workspace-shell__main`
  // and must not widen it or push the composer off screen.
  await expectWorkspaceFits(page)

  await drawer.getByRole('button', { name: 'New conversation', exact: true }).click()
  await expect(drawer).toBeHidden()

  await page.getByPlaceholder('Ask…').fill(prompt)
  await page.getByRole('button', { name: 'Send message', exact: true }).click()
  await expect(page.getByText(`E2E sage answer: ${prompt}`)).toBeVisible()

  await expectNoPageOverflow(page)
  await expectWorkspaceFits(page)
  const composer = await page.getByPlaceholder('Ask…').boundingBox()
  expect(composer).not.toBeNull()
  expect((composer?.y ?? Infinity) + (composer?.height ?? 0)).toBeLessThanOrEqual(PHONE.height)
})

test('response preferences fit a narrow phone and reach the next chat request', async ({ page, accounts }) => {
  await page.setViewportSize({ width: 320, height: 780 })
  await page.goto('/')
  await signIn(page, accounts[0])
  await page.goto('/profile')
  await expect(page.getByText('Your display name and avatar are saved in this browser.')).toBeVisible()
  await expect(page.getByText('Available once you have an account')).toHaveCount(0)

  const group = page.getByRole('group', { name: 'Response preferences' })
  const preferences = {
    verbosity: 'concise',
    rules_citations: 'citation_forward',
    stat_block_format: 'expanded',
    tone: 'warm',
  }
  const controls = [
    ['Answer length', preferences.verbosity],
    ['Citation placement', preferences.rules_citations],
    ['Stat block layout', preferences.stat_block_format],
    ['Tone', preferences.tone],
  ] as const
  await expect(group).toBeVisible()
  await expectNoPageOverflow(page)
  for (const [label, value] of controls) {
    const select = group.getByRole('combobox', { name: label, exact: true })
    const box = await select.boundingBox()
    expect(box?.height).toBeGreaterThanOrEqual(44)
    await select.selectOption(value)
  }

  await page.reload()
  for (const [label, value] of controls) {
    await expect(group.getByRole('combobox', { name: label, exact: true })).toHaveValue(value)
  }
  await page.getByRole('button', { name: 'Back to chat' }).click()
  const prompt = 'What can a scout hear in a quiet forest?'
  await page.getByPlaceholder('Ask…').fill(prompt)
  const [request] = await Promise.all([
    page.waitForRequest((sent) => new URL(sent.url()).pathname === '/chat' && sent.method() === 'POST'),
    page.getByRole('button', { name: 'Send message', exact: true }).click(),
  ])
  expect(request.postDataJSON()).toMatchObject({ prompt, preferences })
  await expect(page.getByText(`E2E sage answer: ${prompt}`)).toBeVisible()

  await page.goto('/profile')
  await group.getByRole('button', { name: 'Reset to defaults' }).click()
  for (const [label] of controls) {
    await expect(group.getByRole('combobox', { name: label, exact: true })).toHaveValue('default')
  }
})

test('Sage and Spell keep separate conversations on a phone', async ({ page, accounts }) => {
  const sage = 'Who can take the Dodge action?'
  const spell = 'What does the Light spell illuminate?'
  const field = page.getByPlaceholder('Ask…')
  const channels = page.getByRole('navigation', { name: 'Channels' })

  async function ask(mode: 'sage' | 'spell', prompt: string): Promise<string> {
    await field.fill(prompt)
    const [reply] = await Promise.all([
      page.waitForResponse((response) => new URL(response.url()).pathname === '/chat'),
      page.getByRole('button', { name: 'Send message', exact: true }).tap(),
    ])
    expect(reply.request().postDataJSON()).toMatchObject({ mode, conversation_id: null })
    await expect(page.getByText(`E2E ${mode} answer: ${prompt}`)).toBeVisible()
    const { conversation_id } = await reply.json() as { conversation_id: string }
    expect(conversation_id).toBeTruthy()
    return conversation_id
  }

  await page.goto('/')
  await signIn(page, accounts[0])
  await page.getByRole('button', { name: 'Sage', exact: true }).tap()
  const sageThread = await ask('sage', sage)
  await field.fill('An unfinished Sage question')
  await channels.getByRole('button', { name: 'Spell', exact: true }).tap()
  await expect(page.getByText(`E2E sage answer: ${sage}`)).toHaveCount(0)
  await expect(field).toHaveValue('')
  expect(await ask('spell', spell)).not.toBe(sageThread)

  await channels.getByRole('button', { name: 'Sage', exact: true }).tap()
  await expect(page.getByText(`E2E sage answer: ${sage}`)).toBeVisible()
  await expect(page.getByText(`E2E spell answer: ${spell}`)).toHaveCount(0)
  await expect(field).toHaveValue('An unfinished Sage question')
  await expectWorkspaceFits(page)
})
