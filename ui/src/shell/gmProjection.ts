import { notifyUnauthorized } from '../api'
import { RevealAnswerSchema } from '../gm/contracts'
import { CUE_STATE_SILENCE_MS, gmReadRefusal, parseGmPicture, streamGmState, type GmPicture, type GmStreamEnd } from './cueStream'
import type { GmRevealSink } from './revealContext'
import { SESSION_REFRESH_EVENT } from './tableSession'

/** One optional consumer of the owner projection, bound to a particular command session. */
export interface ProjectionAudio {
  reserve(): number
  apply(picture: GmPicture, previous: GmPicture | null, order: number, offset?: number): boolean
  poll(signal: AbortSignal, accepted: () => void): Promise<GmStreamEnd | null>
  disconnect(): void
  expire(): void
  clear(): void
}

const POLL_MS = 5000
const STREAM_DISCONNECT_GRACE_MS = 100
const MAX_TIMER_MS = 2_147_483_647
type JsonResult = GmStreamEnd | { kind: 'ok'; value: unknown; offset?: number }

async function readJson(request: typeof fetch, path: string, parent: AbortSignal, headers?: HeadersInit): Promise<JsonResult> {
  const signal = AbortSignal.any([parent, AbortSignal.timeout(5000)])
  const began = Date.now()
  const reply = await request(path, { credentials: 'include', cache: 'no-store', headers, signal })
  const error = await gmReadRefusal(reply)
  signal.throwIfAborted()
  if (error) return error
  if (reply.headers.get('Content-Type')?.startsWith('text/html')) return { kind: 'unsupported' }
  const value: unknown = await reply.json()
  signal.throwIfAborted()
  const server = Date.parse(reply.headers.get('Date') ?? '')
  return { kind: 'ok', value, offset: Number.isFinite(server) ? server + 500 - (began + Date.now()) / 2 : undefined }
}

/** One subscription for a live campaign, including when the media controls are dark. */
export function startGmProjection(campaign: string, session: string, request: typeof fetch, sink: GmRevealSink | null,
  audio: ProjectionAudio | null, budget: { retryAt: number }) {
  const base = `/campaigns/${encodeURIComponent(campaign)}`
  const presenceHeaders = audio ? { 'X-Table-Audio-Presence': '1' } : undefined
  let running = true
  let pageSuspended = false
  let reading: AbortController | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let revealExpiry: ReturnType<typeof setTimeout> | undefined
  let audioExpiry: ReturnType<typeof setTimeout> | undefined
  let probeAt = 0
  let capacityAt = 0
  let aggregateAt = 0
  let failures = 0
  let sessionChanged = false
  let generation: number | undefined
  const unwatch = sink?.watch()
  const canRead = () => running && !pageSuspended && !document.hidden && navigator.onLine

  // Loss of this campaign's only source also covers a Rotate a sheet may already
  // have observed. An obsolete HTTP failure still uses its original ticket.
  const expireReveal = () => {
    if (running) sink?.begin().unknown()
  }
  const clearExpiry = () => {
    clearTimeout(revealExpiry); revealExpiry = undefined
    clearTimeout(audioExpiry); audioExpiry = undefined
  }
  const unknown = () => {
    clearExpiry()
    expireReveal()
    audio?.expire()
  }
  const changeSession = () => {
    if (sessionChanged) return
    sessionChanged = true
    clearExpiry()
    audio?.clear()
    window.dispatchEvent(new Event(SESSION_REFRESH_EVENT))
  }
  const freshReveal = () => {
    clearTimeout(revealExpiry)
    if (sink) revealExpiry = setTimeout(() => { revealExpiry = undefined; expireReveal() }, CUE_STATE_SILENCE_MS)
  }
  const freshAudio = () => {
    clearTimeout(audioExpiry)
    if (audio) audioExpiry = setTimeout(() => { audioExpiry = undefined; audio.expire() }, CUE_STATE_SILENCE_MS)
  }
  const schedule = (ms: number) => {
    clearTimeout(timer)
    if (canRead()) {
      timer = setTimeout(() => void read(), Math.min(MAX_TIMER_MS, Math.max(0, ms)))
    }
  }
  function refusal(result: GmStreamEnd): boolean {
    if (result.kind === 'limited') {
      budget.retryAt = Math.max(budget.retryAt, result.retryAt)
      sink?.limitUntil(budget.retryAt)
      unknown()
      schedule(budget.retryAt - Date.now())
      return true
    }
    if (result.kind !== 'gone' && result.kind !== 'signed-out') return false
    if (result.kind === 'signed-out') { notifyUnauthorized(); audio?.clear() }
    else changeSession()
    unknown()
    return true
  }
  function trackGeneration(gen: number): void {
    if (generation !== undefined && gen <= generation) return
    if (generation !== undefined) window.dispatchEvent(new Event(SESSION_REFRESH_EVENT))
    generation = gen
  }
  function apply(picture: GmPicture, previous: GmPicture | null, order: number,
    ticket: ReturnType<GmRevealSink['begin']> | undefined, offset?: number): boolean {
    if (picture.session?.session_id !== session) {
      ticket?.apply(picture.reveal)
      changeSession()
      return false
    }
    trackGeneration(picture.session.gen)
    if (!previous || picture.reveal !== previous.reveal) {
      ticket?.apply(picture.reveal)
    }
    return !audio || audio.apply(picture, previous, order, offset)
  }
  async function read(): Promise<void> {
    if (!canRead()) return
    if (Date.now() < budget.retryAt) { schedule(budget.retryAt - Date.now()); return }
    const current = new AbortController()
    reading = current
    const { signal } = current
    if (Date.now() >= probeAt) {
      const opening = sink?.begin()
      const initialOrder = audio?.reserve() ?? 0
      let previous: GmPicture | null = null
      const result = await streamGmState(campaign, request, signal, {
        picture(picture, initial, offset) {
          if (signal.aborted || sessionChanged) return false
          const ticket = initial ? opening : picture.reveal !== previous?.reveal && picture.session
            ? sink?.begin({ sessionId: picture.session.session_id, gen: picture.session.gen }) : undefined
          const accepted = apply(picture, previous, initial ? initialOrder : audio?.reserve() ?? 0, ticket, offset)
          if (accepted) { previous = picture; failures = 0; clearExpiry() }
          else if (ticket && !sessionChanged) freshReveal()
          return accepted
        },
      }, audio !== null)
      if (signal.aborted || sessionChanged || !canRead()) return
      if (refusal(result)) return
      if (result.kind === 'reconnect') { unknown(); schedule(0); return }
      if (!revealExpiry) {
        if (previous) expireReveal()
        else opening?.unknown()
      }
      if (!audioExpiry) audio?.expire()
      const wait = Math.min(30_000, 1000 * 2 ** Math.min(failures++, 5))
      if (result.kind === 'full') capacityAt = result.retryAt
      probeAt = Math.max(capacityAt, Date.now() + Math.ceil(wait * (0.75 + Math.random() * 0.5)))
      // WebKit can end a live stream just before notifying the outgoing page
      // that it is hiding. Give pagehide a chance to cancel the fallback read.
      if (result.kind === 'disconnected') {
        schedule(STREAM_DISCONNECT_GRACE_MS)
        return
      }
    }

    if (Date.now() >= aggregateAt) {
      const ticket = sink?.begin()
      const order = audio?.reserve() ?? 0
      try {
        const result = await readJson(request, base + '/snapshot', signal, presenceHeaders)
        signal.throwIfAborted()
        if (result.kind === 'ok') {
          const picture = parseGmPicture(result.value, campaign, audio !== null)
          if (apply(picture, null, order, ticket, result.offset)) freshAudio()
          if (!sessionChanged) freshReveal()
        } else {
          if (refusal(result)) return
          if (result.kind !== 'unsupported') throw new Error()
          // Both routes are optional on older or stream-disabled revisions. Reprobe the aggregate
          // periodically while using the existing owner-authorized domain reads.
          aggregateAt = Date.now() + 30_000
        }
      } catch {
        if (signal.aborted) return
        ticket?.unknown()
        audio?.disconnect()
      }
    }
    if (Date.now() < aggregateAt) {
      const ticket = sink?.begin()
      if (ticket) {
        try {
          const result = await readJson(request, base + '/reveals', signal)
          signal.throwIfAborted()
          if (result.kind !== 'ok') { if (refusal(result)) return; throw new Error() }
          const { state } = RevealAnswerSchema.parse(result.value)
          ticket.apply(state)
          if (state?.session_id !== session) { changeSession(); return }
          trackGeneration(state.gen)
          freshReveal()
        } catch {
          if (signal.aborted) return
          ticket.unknown()
        }
      }
      if (audio) {
        try {
          const error = await audio.poll(signal, freshAudio)
          if (signal.aborted || (error && refusal(error))) return
        } catch {
          if (signal.aborted) return
          audio.disconnect()
        }
      }
    }
    if (!signal.aborted && !sessionChanged) schedule(Math.min(POLL_MS, Math.max(0, probeAt - Date.now())))
  }
  function refresh(): void {
    if (!running || pageSuspended || sessionChanged) return
    reading?.abort()
    clearTimeout(timer)
    unknown()
    probeAt = capacityAt
    failures = 0
    void read()
  }
  function suspendPage(): void {
    if (pageSuspended) return
    pageSuspended = true
    reading?.abort()
    clearTimeout(timer)
    if (!sessionChanged) unknown()
  }
  function resumePage(): void {
    if (!pageSuspended) return
    pageSuspended = false
    refresh()
  }
  document.addEventListener('visibilitychange', refresh)
  window.addEventListener('online', refresh)
  window.addEventListener('offline', refresh)
  window.addEventListener('pagehide', suspendPage)
  window.addEventListener('pageshow', resumePage)
  if (!canRead()) unknown()
  else void read()
  return {
    refresh,
    dispose() {
      running = false
      reading?.abort()
      clearTimeout(timer)
      clearExpiry()
      unwatch?.()
      document.removeEventListener('visibilitychange', refresh)
      window.removeEventListener('online', refresh)
      window.removeEventListener('offline', refresh)
      window.removeEventListener('pagehide', suspendPage)
      window.removeEventListener('pageshow', resumePage)
    },
  }
}
