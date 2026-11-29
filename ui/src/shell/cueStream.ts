import {
  CONTRACT_VERSION, ErrorBodySchema, GmEventSchema, GmSnapshotSchema, RevealStateSchema, revealSlotKey,
  type GmEvent, type RevealLive, type RevealState,
} from '../gm/contracts'
import { readEventStream } from '../gm/readEventStream'
import { tableReadRetryAt } from '../table/readResponse'

export type AudioFrame = Extract<GmEvent, { event: 'audio' }>
export type PresenceFrame = Extract<GmEvent, { event: 'presence' }>
type SessionFrame = Extract<GmEvent, { event: 'session' }>['session']
export const CUE_STATE_SILENCE_MS = 10_000

export interface GmPicture {
  session: SessionFrame | null
  reveal: RevealState | null
  audio: AudioFrame[]
  presence: PresenceFrame | null
}

export interface GmStreamObserver {
  picture(value: GmPicture, initial: boolean, clockOffsetMs?: number): boolean
}

export type GmStreamEnd =
  | { kind: 'retry' | 'disconnected' | 'reconnect' | 'gone' | 'signed-out' | 'unsupported' }
  | { kind: 'limited' | 'full'; retryAt: number }

export async function gmReadRefusal(reply: Response): Promise<GmStreamEnd | null> {
  if (reply.ok) return null
  if (reply.status === 401) return { kind: 'signed-out' }
  if (reply.status === 403) return { kind: 'gone' }
  if (reply.status === 429) return { kind: 'limited', retryAt: tableReadRetryAt(reply) }
  if (reply.status === 503 && reply.headers.has('Retry-After')) return { kind: 'full', retryAt: tableReadRetryAt(reply) }
  if (reply.status === 404) {
    if (reply.headers.get('Content-Type')?.startsWith('application/json')) {
      const body = ErrorBodySchema.safeParse(await reply.json().catch(() => undefined))
      if (body.success && body.data.detail.code === 'not_found') return { kind: 'gone' }
    }
    return { kind: 'unsupported' }
  }
  return { kind: reply.status === 405 ? 'unsupported' : 'retry' }
}

export function audioPair(raw: unknown, session: string): AudioFrame[] {
  if (!Array.isArray(raw) || raw.length !== 2) throw new Error('Incomplete audio state')
  const frames = raw.map((item): AudioFrame => {
    const frame = GmEventSchema.parse(item)
    if (frame.event !== 'audio' || frame.session_id !== session) throw new Error('Invalid audio frame')
    return frame
  })
  if (frames[0].slot !== 'ambience' || frames[1].slot !== 'one_shot' ||
      frames[0].gen !== frames[1].gen || frames[0].audio_epoch !== frames[1].audio_epoch) {
    throw new Error('Mixed audio state')
  }
  return frames
}

/** Shared validation for the SSE opening and its polling resource. */
export function parseGmPicture(raw: unknown, campaign: string, includePresence = false): GmPicture {
  const { frames } = GmSnapshotSchema.parse(raw)
  const session = frames.find((frame) => frame.event === 'session')?.session ?? null
  const reveal = frames.find((frame) => frame.event === 'snapshot')?.state ?? null
  const audio = frames.filter((frame) => frame.event === 'audio')
  const reports = frames.filter((frame) => frame.event === 'presence')
  const presence = reports[0] ?? null
  if ((session && session.campaign_id !== campaign) || frames.some((frame) => frame.event === 'slot')) {
    throw new Error('Invalid opening picture')
  }
  if (session?.state !== 'live') {
    if (reveal || audio.length || presence) throw new Error('Media or reveals outside a live session')
    return { session: null, reveal: null, audio: [], presence: null }
  }
  if (!reveal || reveal.reveal_epoch !== session.reveal_epoch || reports.length > 1 ||
      (presence && (presence.session_id !== session.session_id || presence.gen !== session.gen))) {
    throw new Error('Mixed session picture')
  }
  if (audio.length || includePresence) {
    const [first] = audioPair(audio, session.session_id)
    if (first.gen !== session.gen || first.audio_epoch !== session.audio_epoch) throw new Error('Mixed audio epoch')
  }
  return { session, reveal, audio, presence }
}

// The pending-delivery and stale-text flags can change without replacing the pinned disclosure.
function sameDisclosure(a: RevealLive | null, b: RevealLive | null): boolean {
  if (!a || !b) return a === b
  return a.disclosure_id === b.disclosure_id && a.document_id === b.document_id && a.version === b.version &&
    a.type === b.type && a.mask.length === b.mask.length && a.mask.every((key, i) => key === b.mask[i])
}

function checkRevealAdvance(before: RevealState, next: RevealState): void {
  const prior = new Map(before.slots.map((entry) => [revealSlotKey(entry.slot), entry]))
  for (const entry of next.slots) {
    const old = prior.get(revealSlotKey(entry.slot))
    const delta = entry.seq - (old?.seq ?? 0)
    if (delta < 0 || delta > 1 || (delta === 0 && !sameDisclosure(old?.live ?? null, entry.live))) {
      throw new Error('Unordered reveal update')
    }
  }
}

/** A session epoch can precede the reveal picture or audio pair carrying it. Expose them together. */
class LivePicture {
  private pendingAudio: AudioFrame | null = null
  private value: GmPicture

  constructor(picture: GmPicture) {
    this.value = picture
  }

  get incomplete(): boolean {
    const { session, reveal, audio } = this.value
    return this.pendingAudio !== null || reveal?.reveal_epoch !== session?.reveal_epoch ||
      (audio.length > 0 && audio[0].audio_epoch !== session?.audio_epoch)
  }

  update(frame: GmEvent): GmPicture | null {
    const { session, reveal, audio } = this.value
    if (frame.event === 'ready' || (this.pendingAudio && frame.event !== 'audio')) throw new Error('Incomplete live update')
    if (frame.event === 'tool_lane' || frame.event === 'edit_lane' || frame.event === 'asset') return null
    if (!session || !reveal) throw new Error('Live update without a session')
    if (frame.event === 'session') {
      const next = frame.session
      if (this.incomplete || next.state !== 'live' || next.campaign_id !== session.campaign_id ||
          next.session_id !== session.session_id || next.gen !== session.gen || next.reveal_epoch < session.reveal_epoch ||
          next.audio_epoch < session.audio_epoch || next.audio_epoch > session.audio_epoch + 1) {
        throw new Error('Unordered session update')
      }
      this.value = { ...this.value, session: next }
    } else if (frame.event === 'snapshot' || frame.event === 'slot') {
      const received = frame.event === 'snapshot' ? frame.state : frame
      if (received.session_id !== session.session_id || received.gen !== session.gen ||
          received.reveal_epoch !== session.reveal_epoch) throw new Error('Mixed reveal update')
      let next: RevealState
      if (frame.event === 'snapshot') {
        next = frame.state
      } else {
        const key = revealSlotKey(frame.slot)
        const entry = { slot: frame.slot, seq: frame.seq, live: frame.live }
        const slots = reveal.slots.some((item) => revealSlotKey(item.slot) === key)
          ? reveal.slots.map((item) => revealSlotKey(item.slot) === key ? entry : item)
          : [...reveal.slots, entry]
        next = RevealStateSchema.parse({ ...reveal, reveal_epoch: frame.reveal_epoch, slots })
      }
      checkRevealAdvance(reveal, next)
      this.value = { ...this.value, reveal: next }
    } else if (frame.event === 'audio') {
      if (frame.gen !== session.gen || frame.session_id !== session.session_id || frame.audio_epoch !== session.audio_epoch) {
        throw new Error('Mixed audio update')
      }
      if (!this.pendingAudio) {
        if (frame.slot !== 'ambience') throw new Error('Incomplete audio pair')
        this.pendingAudio = frame
        return null
      }
      const pair = audioPair([this.pendingAudio, frame], session.session_id)
      if (pair.some((item, i) => {
        const old = audio[i]
        return old && (item.seq < old.seq || item.seq > old.seq + 1 || (item.seq === old.seq && !old.playing && item.playing))
      })) throw new Error('Unordered audio update')
      this.pendingAudio = null
      this.value = { ...this.value, audio: pair }
    } else if (frame.event === 'presence') {
      if (frame.session_id !== session.session_id || frame.gen !== session.gen) throw new Error('Mixed listener update')
      this.value = { ...this.value, presence: frame }
    } else {
      return null
    }
    return this.incomplete ? null : this.value
  }
}

/** One private campaign stream, including campaigns waiting for their GM to start a session. */
export async function streamGmState(campaign: string, request: typeof fetch, signal: AbortSignal,
  observe: GmStreamObserver, includePresence = false): Promise<GmStreamEnd> {
  const deadline = new AbortController()
  const timed = AbortSignal.any([signal, deadline.signal])
  const expired = () => deadline.abort()
  let frameDeadline: ReturnType<typeof setTimeout> | undefined = setTimeout(expired, CUE_STATE_SILENCE_MS)
  let idle: ReturnType<typeof setTimeout> | undefined
  let end: GmStreamEnd = { kind: 'retry' }
  let live: LivePicture | null = null
  try {
    const sentAt = Date.now()
    const reply = await request(`/campaigns/${encodeURIComponent(campaign)}/stream`, {
      headers: { Accept: 'text/event-stream', ...(includePresence && { 'X-Table-Audio-Presence': '1' }) },
      credentials: 'include', cache: 'no-store', signal: timed,
    })
    timed.throwIfAborted()
    const refused = await gmReadRefusal(reply)
    timed.throwIfAborted()
    if (refused) return refused
    if (!reply.body || !reply.headers.get('Content-Type')?.startsWith('text/event-stream')) return { kind: 'unsupported' }
    const offset = Date.parse(reply.headers.get('Date') ?? '') + 500 - (sentAt + Date.now()) / 2
    const opening: GmEvent[] = []
    const read = await readEventStream(reply.body, timed, () => {
      clearTimeout(idle)
      idle = setTimeout(expired, CUE_STATE_SILENCE_MS)
    }, (name, data) => {
      const frame = GmEventSchema.parse(JSON.parse(data))
      if (frame.event !== name) return false
      if (frame.event === 'reconnect') {
        if (live && !live.incomplete) end = { kind: 'reconnect' }
        return false
      }
      if (!live) {
        if (opening.length >= 200) return false
        opening.push(frame)
        if (frame.event !== 'ready') return true
        const picture = parseGmPicture({ schema_version: CONTRACT_VERSION, frames: opening }, campaign, includePresence)
        if (!observe.picture(picture, true, Number.isFinite(offset) ? offset : undefined)) return false
        live = new LivePicture(picture)
        opening.length = 0
      } else {
        const next = live.update(frame)
        if (next && !observe.picture(next, false)) return false
      }
      if (!live.incomplete) {
        clearTimeout(frameDeadline)
        frameDeadline = undefined
      } else {
        frameDeadline ??= setTimeout(expired, CUE_STATE_SILENCE_MS)
      }
      return true
    })
    return read === 'eof' && live ? { kind: 'disconnected' } : end
  } catch (error) {
    if (live && !timed.aborted && error instanceof TypeError) return { kind: 'disconnected' }
    return { kind: 'retry' }
  } finally {
    clearTimeout(frameDeadline)
    clearTimeout(idle)
  }
}
