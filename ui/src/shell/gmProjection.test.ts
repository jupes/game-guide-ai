import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { addUnauthorizedListener } from '../api'
import { pictureFixture } from '../gm/revealFixtures'
import { startGmProjection, type ProjectionAudio } from './gmProjection'
import type { GmRevealSink } from './revealContext'
import { SESSION_REFRESH_EVENT } from './tableSession'

const campaign = 'cmp_Harbor', session = 'tss_Test'
const ready = { schema_version: 1, event: 'ready' }
const state = (epoch = 0, gen = 1) => ({ ...pictureFixture({ sessionId: session, epoch }), gen })
function snapshot(epoch = 0, gen = 1): Response {
  return Response.json({ schema_version: 1, frames: [
    { schema_version: 1, event: 'session', session: {
      schema_version: 1, session_id: session, campaign_id: campaign, state: 'live', gen,
      reveal_epoch: epoch, audio_epoch: 0, audio: false, screens: [], started_at: '2026-11-27T01:00:00Z',
      ends_at: '2026-11-27T05:00:00Z', ended_at: null,
    } },
    { schema_version: 1, event: 'snapshot', state: state(epoch, gen) }, ready,
  ] })
}
const full = () => new Response(null, { status: 503, headers: { 'Retry-After': '60' } })
const absent = () => Response.json({ detail: 'Not Found' }, { status: 404 })
const limited = () => new Response(null, { status: 429, headers: { 'Retry-After': '18' } })

function observer() {
  const apply = vi.fn(), unknown = vi.fn(), unwatch = vi.fn()
  const sink = { begin: vi.fn(() => ({ apply, unknown })), watch: vi.fn(() => unwatch), limitUntil: vi.fn() } satisfies GmRevealSink
  return { apply, unknown, unwatch, sink }
}
beforeEach(() => vi.useFakeTimers())
afterEach(() => vi.useRealTimers())

describe('a live campaign with media disabled', () => {
  it.each([
    { navigating: false, drop: false, initial: true },
    { navigating: true, drop: false, initial: true },
    { navigating: true, drop: true, initial: true },
    { navigating: true, drop: true, initial: false },
  ])('leaves time for pagehide after a stream disconnects ($navigating, $drop, $initial)',
    async ({ navigating, drop, initial }) => {
      const { sink, apply } = observer()
      const { frames } = await snapshot(1).json()
      const opening = frames.map((frame: { event: string }) => `event: ${frame.event}\ndata: ${JSON.stringify(frame)}\n\n`).join('')
      let controller: ReadableStreamDefaultController<Uint8Array> | undefined
      const stream = new ReadableStream<Uint8Array>({
        start(target) {
          controller = target
          if (initial) target.enqueue(new TextEncoder().encode(opening))
        },
      })
      const request = vi.fn<typeof fetch>(async path => String(path).endsWith('/stream')
        ? new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } }) : snapshot(2))
      const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
      try {
        await vi.advanceTimersByTimeAsync(0)
        expect(apply.mock.calls).toEqual(initial ? [[state(1)]] : [])
        if (drop) controller?.error(new TypeError('Load failed'))
        else controller?.close()
        await vi.advanceTimersByTimeAsync(10)
        expect(request).toHaveBeenCalledTimes(1)
        if (navigating) window.dispatchEvent(new Event('pagehide'))
        await vi.advanceTimersByTimeAsync(100)
        if (navigating) {
          expect(request).toHaveBeenCalledTimes(1)
          expect(apply.mock.calls).toEqual(initial ? [[state(1)]] : [])
        } else {
          expect(request.mock.calls[1]?.[0]).toBe(`/campaigns/${campaign}/snapshot`)
          expect(apply).toHaveBeenLastCalledWith(state(2))
        }
      } finally { transport.dispose() }
    })

  it.each(['stream', 'snapshot'] as const)('stops the pending %s on pagehide and reads a fresh picture on restore',
    async (blockedRoute) => {
      const { sink, apply, unknown } = observer()
      let pending: AbortSignal | undefined
      const request = vi.fn<typeof fetch>(async (input, init) => {
        const route = String(input).split('/').at(-1)
        if (route === blockedRoute && pending === undefined) {
          pending = init?.signal ?? undefined
          return new Promise((_resolve, reject) => {
            pending?.addEventListener('abort', () => reject(pending?.reason), { once: true })
          })
        }
        return route === 'stream' ? full() : snapshot(3)
      })
      const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
      try {
        await vi.advanceTimersByTimeAsync(0)
        expect(pending?.aborted).toBe(false)
        const before = request.mock.calls.length
        unknown.mockClear()
        window.dispatchEvent(new Event('pagehide'))
        window.dispatchEvent(new Event('online'))
        await vi.advanceTimersByTimeAsync(30_000)
        expect(pending?.aborted).toBe(true)
        expect(request).toHaveBeenCalledTimes(before)
        expect(apply).not.toHaveBeenCalled()
        expect(unknown).toHaveBeenCalledOnce()
        window.dispatchEvent(new Event('pageshow'))
        await vi.advanceTimersByTimeAsync(0)
        expect(unknown).toHaveBeenCalled()
        expect(apply).toHaveBeenCalledExactlyOnceWith(state(3))
      } finally {
        transport.dispose()
      }
    })

  it('polls the unified snapshot on full admission and refreshes the table once on a generation change', async () => {
    const { sink, apply, unwatch } = observer()
    let epoch = 1, gen = 1
    const request = vi.fn<typeof fetch>(async path => String(path).endsWith('/stream') ? full() : snapshot(epoch, gen))
    const changed = vi.fn()
    window.addEventListener(SESSION_REFRESH_EVENT, changed)
    const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
    try {
      await vi.advanceTimersByTimeAsync(0)
      expect(apply).toHaveBeenLastCalledWith(state(1))
      epoch = 2
      await vi.advanceTimersByTimeAsync(5000)
      expect(apply).toHaveBeenLastCalledWith(state(2))
      expect(changed).not.toHaveBeenCalled()
      gen = 2
      await vi.advanceTimersByTimeAsync(10_000)
      expect(changed).toHaveBeenCalledTimes(1)
      expect(request.mock.calls.map(([path]) => String(path).split('/').at(-1))).toEqual(['stream', ...Array(4).fill('snapshot')])
      expect(request.mock.calls.every(([, init]) => !new Headers(init?.headers).has('X-Table-Audio-Presence'))).toBe(true)
    } finally {
      transport.dispose()
      window.removeEventListener(SESSION_REFRESH_EVENT, changed)
    }
    expect(unwatch).toHaveBeenCalledOnce()
  })

  it.each(['stream', 'snapshot', 'reveals'] as const)('honors a shared 429 from %s through visibility and remount', async where => {
    const { sink, apply } = observer()
    const budget = { retryAt: 0 }
    let denied = false
    const request = vi.fn<typeof fetch>(async input => {
      const route = String(input).split('/').at(-1)
      if (!denied && route === where) { denied = true; return limited() }
      if (route === 'stream') return full()
      if (route === 'snapshot') return where === 'reveals' ? absent() : snapshot()
      return Response.json({ schema_version: 1, state: state() })
    })
    let transport = startGmProjection(campaign, session, request, sink, null, budget)
    try {
      await vi.advanceTimersByTimeAsync(0)
      const count = request.mock.calls.length
      expect(sink.limitUntil).toHaveBeenCalledWith(Date.now() + 18_000)
      document.dispatchEvent(new Event('visibilitychange'))
      transport.dispose()
      transport = startGmProjection(campaign, session, request, sink, null, budget)
      await vi.advanceTimersByTimeAsync(17_999)
      expect(request).toHaveBeenCalledTimes(count)
      expect(apply).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(apply).toHaveBeenLastCalledWith(state())
    } finally { transport.dispose() }
  })

  it('recognizes the old HTML shell, reads only owner reveals, and rejects responses to an abandoned scope', async () => {
    const { sink, apply } = observer()
    let finish!: (res: Response) => void
    const request = vi.fn<typeof fetch>(async input => {
      const route = String(input).split('/').at(-1)
      if (route === 'stream') return absent()
      if (route === 'snapshot') return new Response('<html></html>', { headers: { 'Content-Type': 'text/html' } })
      return new Promise<Response>(r => { finish = r })
    })
    const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
    await vi.advanceTimersByTimeAsync(0)
    expect(request.mock.calls.map(([path]) => String(path).split('/').at(-1))).toEqual(['stream', 'snapshot', 'reveals'])
    transport.dispose()
    finish(Response.json({ schema_version: 1, state: state() }))
    await vi.advanceTimersByTimeAsync(30_000)
    expect(apply).not.toHaveBeenCalled()
    expect(request).toHaveBeenCalledTimes(3)
  })

  it('adopts a verified no-live result once and stops polling the old session', async () => {
    const { sink, apply } = observer()
    const request = vi.fn<typeof fetch>(async path => String(path).endsWith('/stream') ? full() :
      Response.json({ schema_version: 1, frames: [ready] }))
    const changed = vi.fn()
    window.addEventListener(SESSION_REFRESH_EVENT, changed)
    const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
    try {
      await vi.advanceTimersByTimeAsync(0)
      expect(apply).toHaveBeenCalledExactlyOnceWith(null)
      document.dispatchEvent(new Event('visibilitychange'))
      await vi.advanceTimersByTimeAsync(60_000)
      expect(changed).toHaveBeenCalledOnce()
      expect(request).toHaveBeenCalledTimes(2)
    } finally {
      transport.dispose()
      window.removeEventListener(SESSION_REFRESH_EVENT, changed)
    }
  })
})

describe('independent reveal and cue ordering', () => {
  const monitor = (): ProjectionAudio => ({
    reserve: () => 1, apply: vi.fn(() => false), poll: vi.fn(async () => null),
    disconnect: vi.fn(), expire: vi.fn(), clear: vi.fn(),
  })

  it('keeps the valid reveal from an opening whose audio lost to a newer local command', async () => {
    const { sink, apply, unknown } = observer()
    const audio = monitor()
    const opening = (await snapshot(5).json()).frames
    opening.splice(-1, 0, ...['ambience', 'one_shot'].map(slot => ({
      schema_version: 1, event: 'audio', slot, session_id: session, gen: 1, audio_epoch: 0, seq: 0, playing: null,
    })))
    const events = opening.map((frame: { event: string }) => `event: ${frame.event}\ndata: ${JSON.stringify(frame)}\n\n`).join('')
    const request: typeof fetch = async path => String(path).endsWith('/stream')
      ? new Response(events, { headers: { 'Content-Type': 'text/event-stream' } }) : new Promise(() => {})
    const transport = startGmProjection(campaign, session, request, sink, audio, { retryAt: 0 })
    try {
      await vi.advanceTimersByTimeAsync(1)
      expect(audio.apply).toHaveBeenCalledOnce()
      expect(apply).toHaveBeenCalledExactlyOnceWith(state(5))
      expect(unknown).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(10_000)
      expect(unknown).toHaveBeenCalledOnce()
    } finally { transport.dispose() }
  })

  it('preserves an accepted legacy reveal through audio poll failure and keeps polling reveals', async () => {
    const { sink, apply, unknown } = observer()
    const audio = monitor()
    vi.mocked(audio.poll).mockRejectedValue(new Error())
    let epoch = 1
    const request: typeof fetch = async input => {
      const url = String(input)
      if (url.endsWith('/stream')) return full()
      if (url.endsWith('/snapshot')) return absent()
      return Response.json({ schema_version: 1, state: state(epoch++) })
    }
    const transport = startGmProjection(campaign, session, request, sink, audio, { retryAt: 0 })
    try {
      await vi.advanceTimersByTimeAsync(0)
      expect(apply).toHaveBeenLastCalledWith(state(1))
      unknown.mockClear()
      await vi.advanceTimersByTimeAsync(10_000)
      expect(audio.disconnect).toHaveBeenCalledTimes(3)
      expect(apply).toHaveBeenLastCalledWith(state(3))
      expect(unknown).not.toHaveBeenCalled()
    } finally { transport.dispose() }
  })

  it('notifies the existing sign-out listener before withdrawing a previously verified reveal', async () => {
    const { sink, unknown } = observer()
    let signedIn = true
    const request: typeof fetch = async input => String(input).endsWith('/stream') ? full()
      : signedIn ? snapshot() : new Response(null, { status: 401 })
    const notify = vi.fn()
    const remove = addUnauthorizedListener(notify)
    const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
    try {
      await vi.advanceTimersByTimeAsync(0)
      unknown.mockClear()
      signedIn = false
      await vi.advanceTimersByTimeAsync(5000)
      expect(notify).toHaveBeenCalledOnce()
      expect(unknown).toHaveBeenCalledOnce()
      expect(notify.mock.invocationCallOrder[0]).toBeLessThan(unknown.mock.invocationCallOrder[0])
    } finally { transport.dispose(); remove() }
  })
})

describe('freshness of the current campaign watcher', () => {
  it.each(['hidden', 'offline', 'closed stream', 'silent stream', 'stalled poll'] as const)(
    'withdraws even a newer sheet read on %s, while retired callbacks cannot change its replacement', async fault => {
      let issued = 0, held = 0
      let view: 'ready' | 'unknown' = 'unknown'
      const sink: GmRevealSink = {
        watch: () => () => {}, limitUntil: () => {},
        begin: () => {
          const order = ++issued
          const set = (value: typeof view) => {
            if (order >= held) { held = order; view = value }
          }
          return { apply: () => set('ready'), unknown: () => set('unknown') }
        },
      }
      let feed!: ReadableStreamDefaultController<Uint8Array>
      const body = new ReadableStream<Uint8Array>({ start(c) { feed = c } })
      let polls = 0
      const request: typeof fetch = async input => {
        if (String(input).endsWith('/stream')) return fault === 'stalled poll' ? full() :
          new Response(body, { headers: { 'Content-Type': 'text/event-stream' } })
        if (fault === 'stalled poll' && ++polls === 1) return snapshot()
        return new Promise(() => {})
      }
      const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
      try {
        if (fault !== 'stalled poll') {
          const { frames } = await snapshot().json()
          for (const frame of frames) feed.enqueue(new TextEncoder().encode(`event: ${frame.event}\ndata: ${JSON.stringify(frame)}\n\n`))
        }
        await vi.advanceTimersByTimeAsync(0)
        expect(view).toBe('ready')
        sink.begin().apply(state()) // A newer, independent read from an open GM sheet.
        if (fault === 'hidden') {
          vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
          document.dispatchEvent(new Event('visibilitychange'))
        } else if (fault === 'offline') {
          vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
          window.dispatchEvent(new Event('offline'))
        } else if (fault === 'closed stream') feed.close()
        await vi.advanceTimersByTimeAsync(fault === 'stalled poll' || fault === 'silent stream' ? 10_000 : 0)
        expect(view).toBe('unknown')
        transport.dispose()
        sink.begin().apply(state())
        await vi.advanceTimersByTimeAsync(30_000)
        expect(view).toBe('ready')
      } finally {
        transport.dispose()
        vi.restoreAllMocks()
      }
    },
  )

  it('rejects a secondary GET failure sent before a successful sheet read, until the verified poll actually expires', async () => {
    const { sink } = observer()
    const tickets: { apply: ReturnType<typeof vi.fn>; unknown: ReturnType<typeof vi.fn> }[] = []
    sink.begin.mockImplementation(() => {
      const ticket = { apply: vi.fn(), unknown: vi.fn() }
      tickets.push(ticket)
      return ticket
    })
    let polls = 0, fail!: (error: Error) => void
    const request: typeof fetch = async input => {
      if (String(input).endsWith('/stream')) return full()
      return ++polls === 1 ? snapshot() : new Promise((_resolve, reject) => { fail = reject })
    }
    const transport = startGmProjection(campaign, session, request, sink, null, { retryAt: 0 })
    try {
      await vi.advanceTimersByTimeAsync(5000)
      const polling = tickets.at(-1)!
      const sheet = sink.begin()
      sheet.apply(state())
      fail(new Error())
      await vi.advanceTimersByTimeAsync(0)
      expect(polling.unknown).toHaveBeenCalledOnce()
      expect(tickets.at(-1)).toBe(sheet)
      expect(sheet.unknown).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(5000)
      expect(tickets.slice(tickets.indexOf(sheet) + 1).some(ticket => ticket.unknown.mock.calls.length === 1)).toBe(true)
    } finally { transport.dispose() }
  })
})
