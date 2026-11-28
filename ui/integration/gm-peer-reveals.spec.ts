import { randomUUID } from 'node:crypto'
import { devices, expect, test, type APIRequestContext, type Page, type Request } from '@playwright/test'
import { TableSnapshotSchema } from '../src/gm/contracts'

function fixture(name: string): string {
  const value = process.env[`TABLE_BROWSER_${name}`]
  if (!value) throw new Error(`Missing peer GM fixture ${name}`)
  return value
}

function watchStream(page: Page, path: string) {
  const pending = new Set<Request>()
  const counts = { peak: 0, opened: 0 }
  page.on('request', req => {
    if (new URL(req.url()).pathname === path) {
      pending.add(req)
      counts.opened++
      counts.peak = Math.max(counts.peak, pending.size)
    }
  })
  page.on('requestfinished', req => pending.delete(req))
  page.on('requestfailed', req => pending.delete(req))
  return counts
}

async function playerSlot(request: APIRequestContext, origin: string, campaign: string) {
  const read = await request.get(`${origin}/table/snapshot?campaign_id=${campaign}`, {
    headers: { Cookie: `gga_session=${fixture('PEER_PLAYER_COOKIE')}` },
  })
  expect(read.status()).toBe(200)
  const { frames } = TableSnapshotSchema.parse(await read.json())
  const slot = frames.find(f => f.event === 'snapshot')?.slots.find(s => s.slot === 'table')
  if (!slot) throw new Error('Expected the seated player to have a public table slot')
  return slot
}

async function gmStreams(request: APIRequestContext, origin: string): Promise<number> {
  const health = await request.get(origin + '/healthz')
  expect(health.status()).toBe(200)
  return (await health.json()).realtime.gm_streams
}

for (const transport of ['live', 'text-only live', 'polling'] as const) {
  test(`a visible peer GM follows another controller's share, update and Stop over ${transport}`,
    async ({ page: writer, browser, browserName, request }, info) => {
      const source = fixture('PLAYER_URL')
      // The text-only peer serves the actual media-disabled application. The polling
      // peer uses a media-enabled instance, with just its SSE request refused.
      const other = fixture(transport === 'text-only live' ? 'TEXT_URL' : 'SCREEN_URL')
      const campaign = fixture('PEER_CAMPAIGN')
      const workspace = `/workspace#campaign=${campaign}&document=${fixture('PEER_DOCUMENT')}`
      const path = `/campaigns/${campaign}`
      const stream = path + '/stream'
      const owner = fixture('PEER_OWNER_COOKIE')
      const handset = devices[browserName === 'webkit' ? 'iPhone 13' : 'Pixel 5']
      // Separate browser processes keep both GM pages visible while the publisher acts.
      const display = await browser.browserType().launch()
      let stopped = false
      let releaseCapability = () => {}
      try {
        const peer = await display.newPage(handset)
        const streams = [watchStream(writer, stream), watchStream(peer, stream)]
        const snapshots: number[] = []
        const refused: number[] = []
        peer.on('response', r => {
          if (new URL(r.url()).pathname === path + '/snapshot' && r.ok()) snapshots.push(performance.now())
        })
        if (transport === 'live') {
          // A slow capability probe used to briefly open a text-only stream
          // before opening another with presence. Return the actual service reply.
          const held = new Promise<void>(resolve => { releaseCapability = resolve })
          await peer.route(other + path + '/cues/capability', async route => {
            const response = await route.fetch()
            await held
            await route.fulfill({ response })
          }, { times: 1 })
        } else if (transport === 'polling') {
          await peer.route(other + stream, route => {
            refused.push(performance.now())
            return route.fulfill({ status: 503, headers: { 'Retry-After': '30' } })
          })
        }
        const controllers = [[writer, source], [peer, other]] as const
        await Promise.all(controllers.map(async ([page, origin]) => {
          await page.context().addCookies([{ name: 'gga_session', value: owner, url: origin + '/', httpOnly: true }])
          await page.goto(origin + workspace)
          if (page === peer && transport === 'live') {
            await expect(peer.getByRole('button', { name: 'End session' })).toBeVisible()
            releaseCapability()
          }
          await expect(page.getByRole('button', { name: 'Reveal to party' })).toBeVisible()
        }))
        await expect.poll(() => gmStreams(request, source)).toBe(1)
        if (transport !== 'polling') {
          await expect.poll(() => gmStreams(request, other)).toBe(1)
          if (transport === 'live') {
            await expect(peer.getByRole('switch', { name: 'Table audio' })).toBeVisible()
            expect(streams[1].opened).toBe(1)
          }
          if (transport === 'text-only live') await expect(peer.getByRole('switch', { name: 'Table audio' })).toHaveCount(0)
        } else {
          await expect.poll(() => snapshots.length).toBeGreaterThan(0)
        }
        const peerDocument = await peer.evaluateHandle(() => document)
        expect(await peerDocument.evaluate(doc => doc.visibilityState)).toBe('visible')
        const incoming = peer.locator('.gm-canvas__reveal-message')
        const stop = peer.locator('.app-header .reveal-indicator').getByRole('button', { name: /^Stop all/ })
        const sheet = writer.getByRole('dialog', { name: 'Reveal Vashti' })
        const timeout = transport === 'polling' ? 10_000 : 5_000

        await writer.getByRole('button', { name: 'Reveal to party' }).tap()
        await sheet.getByRole('button', { name: 'Reveal to the table' }).tap()
        await expect(sheet).toBeHidden()
        await expect(incoming).toHaveText('Revealed · Name & voice · to the table', { timeout })
        await expect(stop).toBeVisible()
        const shared = await playerSlot(request, other, campaign)
        expect(shared.content?.fields.map(f => f.key).sort()).toEqual(['name', 'voice'])

        await writer.getByRole('button', { name: 'Change what the table sees' }).tap()
        await sheet.getByRole('switch', { name: 'Qualifier' }).tap()
        await sheet.getByRole('button', { name: 'Update', exact: true }).tap()
        await expect(sheet).toBeHidden()
        await expect(incoming).toHaveText('Revealed · Name & voice, Qualifier · to the table', { timeout })
        const updated = await playerSlot(request, other, campaign)
        expect(updated.seq).toBeGreaterThan(shared.seq)
        expect(updated.content?.fields.map(f => f.key).sort()).toEqual(['name', 'qualifier', 'voice'])
        expect(updated.content?.fields.find(f => f.key === 'qualifier')?.value).toBe('Harbourmistress')
        if (transport === 'live') {
          await peer.screenshot({ path: info.outputPath('peer-gm-updated.png'), scale: 'css', animations: 'disabled' })
        }

        await writer.getByRole('button', { name: 'Stop showing', exact: true }).tap()
        await expect(writer.getByRole('button', { name: 'Reveal to party' })).toBeVisible()
        stopped = true
        await expect(peer.getByRole('button', { name: 'Reveal to party' })).toBeVisible({ timeout })
        await expect(stop).toHaveCount(0)
        const cleared = await playerSlot(request, other, campaign)
        expect(cleared.seq).toBeGreaterThan(updated.seq)
        expect(cleared.content).toBeNull()
        expect(await peerDocument.evaluate(doc => doc === document && doc.visibilityState === 'visible')).toBe(true)
        expect(streams.map(s => s.peak)).toEqual([1, 1])
        if (transport === 'polling') {
          expect(snapshots.length).toBeGreaterThanOrEqual(4)
          expect(snapshots.length).toBeLessThanOrEqual(2 + Math.ceil((snapshots.at(-1)! - snapshots[0]) / 4_000))
          for (let i = 1; i < refused.length; i++) expect(refused[i] - refused[i - 1]).toBeGreaterThanOrEqual(29_900)
        }
        await expect.poll(() => Promise.all([gmStreams(request, source), gmStreams(request, other)]))
          .toEqual([1, transport === 'polling' ? 0 : 1])
        if (transport === 'live') {
          await peer.screenshot({ path: info.outputPath('peer-gm-stopped.png'), scale: 'css', animations: 'disabled' })
        }
      } finally {
        releaseCapability()
        await display.close()
        if (!stopped) {
          await request.post(source + path + '/reveals/stop', {
            headers: { Origin: source, Cookie: `gga_session=${owner}` },
            data: { schema_version: 1, command_id: randomUUID(), scope: 'all' },
          })
        }
      }
    })
}
