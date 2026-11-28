import { afterEach, describe, expect, it, vi } from 'vitest'
import { liveFixture, pictureFixture } from '../gm/revealFixtures'
import type { RevealState } from '../gm/contracts'
import { CUE_STATE_SILENCE_MS, gmReadRefusal, parseGmPicture, streamGmState, type GmPicture } from './cueStream'

const campaign = 'cmp_A'
const session = 'tss_Table'
const ready = { schema_version: 1, event: 'ready' }
const reconnect = { schema_version: 1, event: 'reconnect' }
const shown = liveFixture('doc_Map', ['name'])
const state = pictureFixture({ epoch: 3, sessionId: session, table: shown })
const snapshot = (picture: RevealState) => ({ schema_version: 1, event: 'snapshot', state: picture })
const header = (revealEpoch = 3, audioEpoch = 2) => ({ schema_version: 1, event: 'session', session: {
  schema_version: 1, session_id: session, campaign_id: campaign, state: 'live', gen: 1,
  reveal_epoch: revealEpoch, audio_epoch: audioEpoch, audio: true, screens: [],
  started_at: '2026-11-27T19:00:00Z', ends_at: '2026-11-27T23:00:00Z', ended_at: null,
} })
const audio = (epoch = 2) => ['ambience', 'one_shot'].map((slot) => ({
  schema_version: 1, event: 'audio', slot, seq: 0, playing: null, gen: 1, audio_epoch: epoch, session_id: session,
}))
const opening = [header(), snapshot(state), ...audio(), ready]
const cleared = { ...state, reveal_epoch: 4, slots: [{ ...state.slots[0], seq: 2, live: null }] }
const wire = (frames: { event: string }[]) => frames.map((frame) => `event: ${frame.event}\ndata: ${JSON.stringify(frame)}\n\n`).join('')

async function consume(frames: { event: string }[], media = false) {
  const received: GmPicture[] = []
  const request = vi.fn<typeof fetch>(async () => new Response(wire(frames), { headers: { 'Content-Type': 'text/event-stream' } }))
  const end = await streamGmState(campaign, request, new AbortController().signal, {
    picture(value) { received.push(value); return true },
  }, media)
  return { received, end, headers: new Headers(request.mock.calls[0][1]?.headers) }
}

afterEach(() => vi.useRealTimers())

describe('one authenticated GM picture', () => {
  it('accepts a ready-only opening without minting audio authority or asking for presence', async () => {
    const { end, received, headers } = await consume([ready, reconnect])
    expect(end.kind).toBe('reconnect')
    expect(received).toEqual([{ session: null, reveal: null, audio: [], presence: null }])
    expect(headers.get('X-Table-Audio-Presence')).toBeNull()
    const legacy = { schema_version: 1, frames: [header(), snapshot(state), ready] }
    expect(parseGmPicture(legacy, campaign).reveal).toEqual(state)
    expect(() => parseGmPicture(legacy, campaign, true)).toThrow()
    expect((await consume(opening, true)).headers.get('X-Table-Audio-Presence')).toBe('1')
  })

  it.each([
    [header(4), snapshot(state), ...audio(), ready],
    [header(), snapshot({ ...state, gen: 2 }), ...audio(), ready],
    [header(), snapshot({ ...state, session_id: 'tss_Other' }), ...audio(), ready],
    [header(), snapshot(state), ...audio(8), ready],
    [header(), snapshot(state), audio()[0], ready],
    [...audio(), ready],
    [header(), snapshot(state), ...audio()],
  ].map((frames) => [frames] as const))('withholds mixed or incomplete opening frames', async (frames) => {
    const { received, end } = await consume(frames)
    expect(end.kind).toBe('retry')
    expect(received).toEqual([])
  })

  it('updates same-sequence disclosure metadata, accepts an empty narrowing and releases both changed epochs atomically', async () => {
    const stale = { ...state, slots: [{ ...state.slots[0], live: { ...shown, stale_text: true } }] }
    const epochOnly = { ...cleared, reveal_epoch: 5 }
    const { received, end } = await consume([
      ...opening, snapshot(stale), header(4, 3), snapshot(cleared), ...audio(3), header(5, 3), snapshot(epochOnly), reconnect,
    ])
    expect(end.kind).toBe('reconnect')
    expect(received.map((p) => p.reveal)).toEqual([state, stale, cleared, epochOnly])
    expect(received[1].audio).toBe(received[0].audio)
    expect(received[2].audio[0].audio_epoch).toBe(3)
    expect(received[3].audio).toBe(received[2].audio)
  })

  it('applies an individually sequenced slot and refuses a gap, regression or conflicting equal sequence', async () => {
    const slot = { schema_version: 1, event: 'slot', session_id: session, gen: 1, reveal_epoch: 4, ...cleared.slots[0] }
    const ok = await consume([...opening, header(4), slot, reconnect])
    expect(ok.end.kind).toBe('reconnect')
    expect(ok.received[1].reveal).toEqual(cleared)
    for (const rejected of [{ ...slot, seq: 1 }, { ...slot, seq: 2, live: shown }, { ...slot, seq: 4 }]) {
      const { end, received } = await consume([...opening, header(4), slot, rejected])
      expect(end.kind).toBe('retry')
      expect(received).toHaveLength(2)
    }
  })

  it('keeps the last complete picture on a cross-session, generation, regressive epoch, or split audio update', async () => {
    const head = header()
    for (const unsafe of [
      [{ ...head, session: { ...head.session, session_id: 'tss_Other' } }],
      [{ ...head, session: { ...head.session, gen: 2 } }],
      [header(2)], [header(3, 1)], [header(4), snapshot(state)], [audio()[0], snapshot(cleared)],
    ]) {
      const { end, received } = await consume([...opening, ...unsafe, reconnect])
      expect(end.kind).toBe('retry')
      expect(received).toHaveLength(1)
    }
  })

  it('times out a partial update even while the server sends heartbeat bytes', async () => {
    vi.useFakeTimers()
    let writer!: ReadableStreamDefaultController<Uint8Array>
    const body = new ReadableStream<Uint8Array>({ start(controller) { writer = controller } })
    const receive = vi.fn(() => true)
    const done = streamGmState(campaign, async () => new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }),
      new AbortController().signal, { picture: receive })
    writer.enqueue(new TextEncoder().encode(wire([...opening, header(4)])))
    await vi.advanceTimersByTimeAsync(CUE_STATE_SILENCE_MS - 1)
    writer.enqueue(new TextEncoder().encode(': heartbeat\n\n'))
    await vi.advanceTimersByTimeAsync(1)
    expect(await done).toEqual({ kind: 'retry' })
    expect(receive).toHaveBeenCalledTimes(1)
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('private GM read refusals', () => {
  it('distinguishes the shared read budget, stream capacity and ordinary unavailability', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(Date.UTC(2026, 10, 27))
    const headers = { 'Retry-After': new Date(Date.now() + 12_000).toUTCString() }
    expect(await gmReadRefusal(new Response(null, { status: 429, headers }))).toEqual({ kind: 'limited', retryAt: Date.now() + 12_000 })
    expect(await gmReadRefusal(new Response(null, { status: 503, headers }))).toEqual({ kind: 'full', retryAt: Date.now() + 12_000 })
    expect(await gmReadRefusal(new Response(null, { status: 503 }))).toEqual({ kind: 'retry' })
  })

  it('withdraws authority on canonical owner refusal and recognizes a deployment without a stream route', async () => {
    const json = (detail: unknown) => Response.json({ detail }, { status: 404 })
    expect(await gmReadRefusal(json({ code: 'not_found', retryable: false, message: "That isn't available." }))).toEqual({ kind: 'gone' })
    expect(await gmReadRefusal(json('Not Found'))).toEqual({ kind: 'unsupported' })
    expect(await gmReadRefusal(new Response('Not found', { status: 404 }))).toEqual({ kind: 'unsupported' })
    expect(await gmReadRefusal(new Response(null, { status: 401 }))).toEqual({ kind: 'signed-out' })
  })
})
