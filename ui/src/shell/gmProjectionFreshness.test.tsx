import { act, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { liveFixture, pictureFixture } from '../gm/revealFixtures'
import { defaultWorkbenchRoute, flush, live, mountSelected, type Call, type Route } from '../testing/workbenchHarness'
import { startGmProjection } from './gmProjection'

afterEach(() => {
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
})

const published = liveFixture('doc_a', ['name'])
const opening = pictureFixture({ table: published })

async function openStream(route: Route) {
  await mountSelected(() => <></>, { route })
  await waitFor(() => expect(live.reveals.status).toBe('none'))
  const { session_id, gen, reveal_epoch } = opening
  const frames = [
    { schema_version: 1, event: 'session', session: {
      schema_version: 1, session_id, gen, reveal_epoch, campaign_id: 'cmp_A', state: 'live',
      audio_epoch: 0, audio: false, screens: [], started_at: '2026-11-27T01:00:00Z',
      ends_at: '2026-11-27T05:00:00Z', ended_at: null,
    } },
    { schema_version: 1, event: 'snapshot', state: opening },
    { schema_version: 1, event: 'ready' },
  ]
  const body = new ReadableStream<Uint8Array>({ start(controller) {
    const events = frames.map(frame => `event: ${frame.event}\ndata: ${JSON.stringify(frame)}\n\n`).join('')
    controller.enqueue(new TextEncoder().encode(events))
  } })
  const fetchStream = vi.fn(async () => new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }))
  const transport = startGmProjection('cmp_A', session_id, fetchStream, live.revealSink, null, { retryAt: 0 })
  await waitFor(() => expect(live.reveals.state).toEqual(opening))
  return { transport, fetchStream }
}

function offline() {
  vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
  act(() => window.dispatchEvent(new Event('offline')))
}

it.each(['an edit', 'a link rotation'] as const)('withdraws reveal information offline after the sheet verified %s', async change => {
  const fresh = change === 'an edit'
    ? pictureFixture({ table: { ...published, stale_text: true } })
    : { ...pictureFixture({ epoch: opening.reveal_epoch + 1, gen: opening.gen + 1 }),
      slots: [{ ...opening.slots[0], seq: opening.slots[0].seq + 1, live: null }] }
  let sheetRead = false
  const { transport, fetchStream } = await openStream(call =>
    call.url.endsWith('/reveals') && sheetRead ? { status: 200, body: { schema_version: 1, state: fresh } } : defaultWorkbenchRoute(call))
  try {
    sheetRead = true
    act(() => live.reveals.openSheet(published.document_id))
    await waitFor(() => expect(live.reveals.state).toEqual(fresh))

    offline()
    expect(live.reveals.status).toBe('unknown')
    expect(fetchStream).toHaveBeenCalledOnce()
  } finally {
    transport.dispose()
  }
})

const readTimings = ['buffered before hiding', 'released after returning to the tab', 'requested while offline']
it.each(readTimings)('keeps a sheet response %s from reviving an unverified picture', async timing => {
  let defer = false
  let held: Call | undefined
  const { transport, fetchStream } = await openStream(call => {
    if (defer && call.url.endsWith('/reveals')) {
      held = call
      return 'defer'
    }
    return defaultWorkbenchRoute(call)
  })
  try {
    defer = true
    if (timing !== 'requested while offline') {
      act(() => live.reveals.openSheet(published.document_id))
      await waitFor(() => expect(held).toBeDefined())
      vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
      act(() => document.dispatchEvent(new Event('visibilitychange')))
    } else {
      offline()
      act(() => live.reveals.openSheet(published.document_id))
    }
    expect(live.reveals.status).toBe('unknown')
    if (timing === 'released after returning to the tab') {
      fetchStream.mockResolvedValueOnce(new Response(new ReadableStream(), { headers: { 'Content-Type': 'text/event-stream' } }))
      vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
      act(() => document.dispatchEvent(new Event('visibilitychange')))
    }
    const { slots } = opening
    const fresh = { ...opening, reveal_epoch: opening.reveal_epoch + 1,
      slots: [{ ...slots[0], seq: slots[0].seq + 1, live: null }] }
    held?.reply({ status: 200, body: { schema_version: 1, state: fresh } })
    await flush()
    expect(live.reveals.status).toBe('unknown')
  } finally {
    transport.dispose()
  }
})
