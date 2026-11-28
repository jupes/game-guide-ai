import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { liveFixture, pictureFixture } from '../gm/revealFixtures'
import { campaignFixture, defaultWorkbenchRoute, flush, live, mountSelected, revealPicture, run } from '../testing/workbenchHarness'
import { RevealIndicator } from './RevealIndicator'
import { readPendingStops } from './revealStopMarker'

const documentId = 'doc_a'
const table = liveFixture(documentId, ['name'])
const picture = pictureFixture({ table })
const identity = { sessionId: picture.session_id, gen: picture.gen }

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
  window.history.replaceState(null, '', '/')
})

it('orders complete pictures, including delivery and stale-text changes at the same slot sequence', async () => {
  await mountSelected(() => <></>)
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  const sink = live.revealSink!
  const latePoll = sink.begin()
  act(() => sink.begin().apply(picture))
  const stale = pictureFixture({ table: { ...table, stale_text: true } })
  act(() => sink.begin(identity).apply(stale))
  act(() => latePoll.apply(picture))
  expect(live.reveals.state).toEqual(stale)

  const regressedSlot = { ...picture, slots: [{ ...picture.slots[0], seq: 0 }] }
  act(() => sink.begin().apply(regressedSlot))
  expect(live.reveals.state).toEqual(stale)
  const rotated = pictureFixture({ gen: identity.gen + 1, table: null })
  act(() => sink.begin().apply(rotated))
  act(() => sink.begin(identity).apply(stale))
  act(() => sink.begin().apply(stale))
  expect(live.reveals.state).toEqual(rotated)
  act(() => sink.begin().apply(null))
  act(() => sink.begin({ sessionId: rotated.session_id, gen: rotated.gen }).apply(rotated))
  expect(live.reveals.status).toBe('none')
  await flush()
})

it('keeps a healthy channel through a failed sheet read and rejects a retired watcher in the same campaign', async () => {
  let fail = false
  await mountSelected(() => <></>, { route: call => fail && call.url.endsWith('/reveals')
    ? { status: 503 } : defaultWorkbenchRoute(call) })
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  const sink = live.revealSink!
  const release = sink.watch()
  const opening = sink.begin()
  act(() => opening.apply(picture))
  fail = true
  await run(() => live.reveals.refresh())
  expect(live.reveals.status).toBe('live')
  release()
  const next = sink.watch()
  const poll = sink.begin()
  act(() => poll.apply(null))
  act(() => { opening.unknown(); opening.apply(picture) })
  expect(live.reveals.status).toBe('none')
  next()
})

it('expires only the trusted picture and withholds stale titles when the combined indicator is open', async () => {
  await mountSelected(() => <RevealIndicator imageOpen />)
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  const sink = live.revealSink!
  const earlierRead = sink.begin()
  const current = sink.begin()
  act(() => current.apply(picture))
  const group = await screen.findByRole('group', { name: 'Live at the table' })
  await userEvent.setup().click(within(group).getByRole('button', { name: '1 live' }))
  await within(group).findByText('Ondrey (table)')
  act(() => earlierRead.unknown())
  expect(within(group).getByText('Ondrey (table)')).toBeVisible()
  act(() => current.unknown())
  expect(within(group).getByText('Reconnecting…')).toBeVisible()
  expect(within(group).queryByText('Ondrey (table)')).toBeNull()
  expect(within(group).getByRole('button', { name: 'Stop all' })).toBeEnabled()
})

it('retains a locally pending Stop and blocks further widening until its own acknowledgment', async () => {
  const { server } = await mountSelected(() => <RevealIndicator />, {
    route: call => call.url.endsWith('/reveals/stop') ? 'defer' : defaultWorkbenchRoute(call),
  })
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  const sink = live.revealSink!
  act(() => sink.begin().apply(picture))
  act(() => live.reveals.stop('*'))
  const stop = await waitFor(() => {
    const call = server.calls.find(call => call.url.endsWith('/reveals/stop'))
    expect(call).toBeDefined()
    return call!
  })
  const empty = pictureFixture({ epoch: picture.reveal_epoch + 1 })
  act(() => sink.begin(identity).apply(empty))
  expect(screen.getByText('Stopping…')).toBeVisible()
  expect(readPendingStops('ada@example.com')).toHaveLength(1)
  const request = { document_id: documentId, session_id: picture.session_id, reveal_epoch: empty.reveal_epoch,
    version: table.version, mask: ['name'], audience: { kind: 'table' as const } }
  expect(await run(() => live.reveals.confirm(request, 'cmd_secondIntent000001'))).toEqual({ kind: 'blocked' })
  act(() => stop.reply({ status: 200, body: { schema_version: 1, state: empty } }))
  await waitFor(() => expect(live.reveals.stopping.size).toBe(0))
  expect(readPendingStops('ada@example.com')).toHaveLength(0)
})

it('honors a shared read limit, allows Stop, and ignores callbacks from the previous campaign', async () => {
  const { server } = await mountSelected(() => <></>, { route: call => call.url.endsWith('/reveals/stop')
    ? { status: 200, body: revealPicture(null) } : defaultWorkbenchRoute(call) })
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  const sink = live.revealSink!
  const unwatch = sink.watch()
  sink.limitUntil(Date.now() + 10_000)
  await run(() => live.reveals.refresh())
  expect(server.calls.filter(call => call.url.endsWith('/reveals'))).toHaveLength(1)
  act(() => live.reveals.stop('*'))
  await waitFor(() => expect(server.calls.some(call => call.url.endsWith('/reveals/stop'))).toBe(true))
  const deferred = sink.begin()
  await run(() => live.campaign.selectCampaign(campaignFixture('cmp_B')))
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  unwatch()
  act(() => { deferred.apply(picture); deferred.unknown() })
  expect(live.reveals.status).toBe('none')
  expect(live.revealSink).not.toBe(sink)
})
