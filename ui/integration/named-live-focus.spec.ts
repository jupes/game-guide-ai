import { randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { TableSessionAnswerSchema } from '../src/gm/contracts'

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing named live item fixture ${name}`)
  return value
}

test('peer changes move focus away from a removed or replaced named Stop', async ({ page, request }, info) => {
  const origin = fixture('PLAYER_URL'), other = fixture('SCREEN_URL')
  const campaign = fixture('PEER_CAMPAIGN'), publicDoc = fixture('PEER_DOCUMENT'), privateDoc = fixture('PEER_PRIVATE_DOCUMENT')
  const cookie = fixture('PEER_OWNER_COOKIE')
  await page.context().addCookies([{ name: 'gga_session', value: cookie, url: origin + '/' }])
  const peer = other + '/campaigns/' + campaign
  const headers = { Origin: other, Cookie: 'gga_session=' + cookie }
  async function session() {
    const result = await request.get(peer + '/table-session', { headers })
    expect(result.status()).toBe(200)
    const answer = TableSessionAnswerSchema.parse(await result.json())
    if (answer.session?.state !== 'live') throw new Error('The peer campaign has no live table')
    return answer.session
  }
  async function write(path: string, body: object) {
    const result = await request.post(peer + path, { headers, data: { schema_version: 1, command_id: randomUUID(), ...body } })
    expect(result.status(), await result.text()).toBe(200)
  }
  async function share(document: string, audience: object) {
    const current = await session()
    await write('/reveals', { document_id: document, session_id: current.session_id,
      reveal_epoch: current.reveal_epoch, version: 1, mask: ['name'], audience })
  }
  const audio = '/sessions/' + (await session()).session_id + '/audio'
  async function play(cue: string) {
    await write(audio + '/play', { cue_id: cue, loop: true, audio_epoch: (await session()).audio_epoch })
  }
  const observerStops: string[] = []
  page.on('request', req => {
    const path = new URL(req.url()).pathname
    if (req.method() === 'POST' && (path.endsWith('/audio/stop') || path.endsWith('/reveals/stop'))) observerStops.push(path)
  })
  let cleared = false
  try {
    await share(publicDoc, { kind: 'table' })
    await share(privateDoc, { kind: 'participants', participant_ids: [fixture('PEER_SEAT')] })
    await page.goto(`${origin}/workspace#campaign=${campaign}&document=${publicDoc}`)
    const group = page.getByRole('group', { name: 'Live at the table' })
    const toggle = group.getByRole('button', { name: /^\d+ live$/ })
    const list = group.getByRole('list', { name: 'Live reveals and sounds' })
    await expect(toggle).toHaveText(/2 live/)
    await toggle.press('Enter')
    const publicStop = list.getByRole('button', { name: 'Stop showing Vashti', exact: true })
    const privateStop = list.getByRole('button', { name: 'Stop showing Maris', exact: true })
    await publicStop.focus()
    await expect(publicStop).toBeFocused()
    await write('/reveals/stop', { scope: 'document', document_id: publicDoc })
    await expect(publicStop).toHaveCount(0)
    await expect(privateStop).toBeVisible()
    await expect(toggle).toBeFocused()
    await page.screenshot({ path: info.outputPath('remaining-live-item-focus.png'), scale: 'css', animations: 'disabled' })
    await page.keyboard.press('Enter')
    await expect(list).toBeHidden()
    await page.keyboard.press('Enter')
    await expect(privateStop).toBeVisible()

    await play(fixture('PEER_RAIN'))
    const rain = list.getByRole('button', { name: 'Stop Harbour rain' })
    await rain.focus()
    await expect(rain).toBeFocused()
    await play(fixture('PEER_BELLS'))
    await expect(list.getByRole('button', { name: 'Stop Lantern bells' })).toBeVisible()
    await expect(toggle).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(list).toBeHidden()
    await page.keyboard.press('Enter')
    await privateStop.focus()
    const sage = page.getByRole('button', { name: 'Sage', exact: true })
    await sage.focus()
    await write('/reveals/stop', { scope: 'document', document_id: privateDoc })
    await expect(privateStop).toHaveCount(0)
    await expect(sage).toBeFocused()

    await page.setViewportSize({ width: 844, height: 600 })
    const strip = page.getByRole('region', { name: 'Live table audio' })
    const bells = strip.getByRole('button', { name: 'Stop Lantern bells' })
    await bells.focus()
    await expect(bells).toBeFocused()
    // Two separately saved cues can have the same title. The button must not
    // silently inherit the new target while a keyboard user is on it.
    await play(fixture('PEER_OTHER_BELLS'))
    await expect(strip).toBeFocused()
    await expect(bells).toBeVisible()
    await page.keyboard.press('Enter')
    await expect(bells).toBeVisible()
    await bells.focus()
    await write(audio + '/stop', { cue_id: fixture('PEER_OTHER_BELLS') })
    await expect(strip).toBeHidden()
    await expect(page.getByRole('button', { name: 'GM', pressed: true })).toBeFocused()
    expect(observerStops).toEqual([])
    cleared = true
  } finally {
    if (!cleared) {
      await write(audio + '/stop', { cue_id: null })
      await write('/reveals/stop', { scope: 'all' })
    }
  }
})
