import { randomBytes } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { TableSessionAnswerSchema } from '../src/gm/contracts'

declare global {
  interface Window {
    releasePolicyViolations: Array<{ directive: string; resource: string }>
  }
}

function fixture(name: string): string {
  const value = process.env[`RELEASE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing release browser fixture ${name}`)
  return value
}

test('the release image enforces CSP through a signed mobile table flow', async ({ page, request }) => {
  const origin = fixture('ORIGIN')
  const campaign = fixture('CAMPAIGN')
  const replacement = fixture('REPLACEMENT')
  const campaignUrl = `${origin}/campaigns/${campaign}`
  const tablePath = `/table?campaign_id=${campaign}`
  const headers = { Origin: origin, 'Sec-Fetch-Site': 'same-origin', 'Sec-Fetch-Mode': 'cors' }
  const login = await request.post(`${origin}/auth/login`, {
    data: { email: fixture('EMAIL'), password: fixture('PASSWORD') },
  })
  expect(login.status()).toBe(200)
  const [account] = login.headersArray().filter(({ name, value }) =>
    name.toLowerCase() === 'set-cookie' && value.startsWith('gga_session='))
  if (!account) throw new Error('The owner login did not set an account cookie')
  const ownerHeaders = { ...headers, Cookie: account.value.split(';', 1)[0] }

  const mint = await request.post(`${origin}/table/screen`, {
    headers: ownerHeaders, data: { schema_version: 1, campaign_id: campaign },
  })
  expect(mint.status()).toBe(200)
  const grant = mint.headersArray().find(({ name, value }) =>
    name.toLowerCase() === 'set-cookie' && value.startsWith('gga_screen='))
  if (!grant) throw new Error('The screen mint did not set a grant cookie')
  await page.context().addCookies([{
    name: 'gga_screen', value: grant.value.split(';', 1)[0].slice('gga_screen='.length),
    domain: new URL(origin).hostname, path: '/table', httpOnly: true, secure: true, sameSite: 'Strict',
  }])

  await page.addInitScript(() => {
    window.releasePolicyViolations = []
    document.addEventListener('securitypolicyviolation', event => {
      window.releasePolicyViolations.push({ directive: event.effectiveDirective, resource: event.blockedURI })
    })
  })
  const violations = () => page.evaluate(() => window.releasePolicyViolations)
  const streamOpened = page.waitForResponse(response =>
    new URL(response.url()).pathname === '/table/stream' && response.status() === 200)
  await page.goto(origin + tablePath)
  await streamOpened
  const initial = page.getByRole('heading', { name: fixture('INITIAL_TITLE'), exact: true })
  await expect(initial).toBeVisible()
  await expect(page.getByRole('button', { name: 'Leave table' })).toBeVisible()

  const sound = page.getByRole('region', { name: 'Table sound' })
  await expect(sound.getByText('Your GM is playing something')).toBeVisible()
  const asset = page.waitForResponse(response =>
    new URL(response.url()).pathname.startsWith('/table/assets/')
    && (response.status() === 200 || response.status() === 206))
  const listening = page.waitForResponse(response =>
    new URL(response.url()).pathname === '/table/presence' && response.status() === 204
    && response.request().method() === 'POST' && response.request().postDataJSON()?.state === 'listening')
  await sound.getByRole('button', { name: 'Tap to enable sound' }).tap()
  const cue = await asset
  expect(await cue.headerValue('content-type')).toBe('audio/mpeg')
  await listening
  await expect(sound.getByRole('button', { name: 'Mute', exact: true })).toBeVisible()

  const current = await request.get(campaignUrl + '/table-session', { headers: ownerHeaders })
  expect(current.status()).toBe(200)
  const { session } = TableSessionAnswerSchema.parse(await current.json())
  if (!session) throw new Error('The GM lost the live table session')
  const command = () => ({ schema_version: 1, command_id: randomBytes(16).toString('base64url') })
  const shared = await request.post(campaignUrl + '/reveals', {
    headers: ownerHeaders,
    data: {
      ...command(), session_id: session.session_id, reveal_epoch: session.reveal_epoch,
      document_id: replacement, version: 1, mask: ['name'], audience: { kind: 'table' },
    },
  })
  expect(shared.status()).toBe(200)
  const next = page.getByRole('heading', { name: fixture('REPLACEMENT_TITLE'), exact: true })
  await expect(next).toBeVisible()
  await expect(initial).toBeHidden()

  const stopped = await request.post(campaignUrl + '/reveals/stop', {
    headers: ownerHeaders, data: { ...command(), scope: 'document', document_id: replacement },
  })
  expect(stopped.status()).toBe(200)
  await expect(next).toBeHidden()
  await expect(page.getByRole('button', { name: 'Leave table' })).toBeVisible()
  expect(await violations()).toEqual([])

  // Prove the listener sees a violation once the ordinary flow is finished.
  await page.evaluate(() => {
    const style = document.createElement('style')
    style.textContent = 'body { --release-csp-test: 1 }'
    document.head.append(style)
  })
  await expect.poll(violations).toEqual([{ directive: 'style-src-elem', resource: 'inline' }])
})
