import { createContext, useContext, useEffect, useMemo, useSyncExternalStore, type ReactNode, type Ref, type RefCallback } from 'react'
import { notifyUnauthorized } from '../api'
import { AudioSettingsAnswerSchema, CONTRACT_VERSION, GmEventSchema, type CuePlayRequest, type CueStopRequest } from '../gm/contracts'
import { AudioLiveStrip } from '../gm/AudioLiveStrip'
import { useCampaign } from './campaignContext'
import { CueStopCourier, cueStops } from './cueStopCourier'
import { audioPair, gmReadRefusal, type AudioFrame, type GmStreamEnd, type PresenceFrame } from './cueStream'
import { startGmProjection } from './gmProjection'
import { useGmRevealSink, type GmRevealSink } from './revealContext'
import { CurrentUserContext } from './currentUser'
import { useLibraryPanel } from './libraryPanel'
import { SESSION_REFRESH_EVENT, useTableSession } from './tableSession'
import { mintCommandId } from './tableSessionApi'
import { GmCueMonitor } from './gmCueMonitor'

interface State {
  frames: readonly AudioFrame[]
  connected: boolean
  pendingPlay: boolean
  pendingStops: number
  failedPlay: CuePlayRequest | null
  stopError: string | null
  presence: PresenceFrame | null
  audioEnabled: boolean | null
  clockOffsetMs: number
  enabling: boolean
  disabling: boolean
  settingError: string | null
}
const EMPTY: State = { frames: [], connected: false, pendingPlay: false, pendingStops: 0, failedPlay: null, stopError: null,
  presence: null, audioEnabled: null, clockOffsetMs: 0, enabling: false, disabling: false, settingError: null }

// eslint-disable-next-line react-refresh/only-export-components -- separately exercised command and ordering state
export class CuePlayback {
  private state: State = EMPTY
  private listeners = new Set<() => void>()
  private controller: AbortController | null = null
  private latestRead = 0
  private nextRead = 0
  private stopRevision = 0
  private settingsEpoch = -1
  private settingIntent = 0
  private readBudget = { retryAt: 0 }
  private readonly path: string
  private readonly campaign: string
  private readonly session: string
  private readonly fetchImpl: typeof fetch
  private readonly account: string
  private readonly courier: CueStopCourier
  readonly monitor: GmCueMonitor

  constructor(campaign: string, session: string, fetchImpl: typeof fetch = fetch,
    account = '', courier = new CueStopCourier()) {
    this.session = session
    this.campaign = campaign
    this.fetchImpl = fetchImpl
    this.account = account
    this.courier = courier
    this.monitor = new GmCueMonitor(campaign, fetchImpl)
    this.path = `/campaigns/${encodeURIComponent(campaign)}/sessions/${encodeURIComponent(session)}/audio`
  }

  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }
  snapshot = () => this.state

  private patch(change: Partial<State>): void {
    this.state = { ...this.state, ...change }
    if ('frames' in change || 'connected' in change || 'audioEnabled' in change || 'clockOffsetMs' in change) {
      this.monitor.update(this.state.frames, this.state.connected, this.state.audioEnabled !== false, this.state.clockOffsetMs)
    }
    for (const listener of this.listeners) listener()
  }

  private settings(enabled: boolean, epoch: number): void {
    if (!Number.isSafeInteger(epoch) || epoch < Math.max(this.settingsEpoch, this.state.frames[0]?.audio_epoch ?? -1)) return
    this.settingsEpoch = epoch
    if (this.state.audioEnabled !== enabled) this.patch({ audioEnabled: enabled })
  }

  private async readPresence(signal: AbortSignal): Promise<GmStreamEnd | null> {
    try {
      const fetchImpl = this.fetchImpl
      const reply = await fetchImpl(this.path + '/presence', {
        credentials: 'include', cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(4000)]),
      })
      if ([401, 403, 429].includes(reply.status)) return gmReadRefusal(reply)
      if (!reply.ok) throw new Error()
      const frame = GmEventSchema.parse(await reply.json())
      if (frame.event !== 'presence' || frame.session_id !== this.session || frame.gen !== this.state.frames[0]?.gen) throw new Error()
      if (signal.aborted || !this.state.connected) return null
      this.patch({ presence: frame })
      const flag = reply.headers.get('X-Table-Audio-Enabled')
      const epoch = reply.headers.get('X-Table-Audio-Epoch')
      if ((flag === '1' || flag === '0') && epoch && /^\d+$/.test(epoch)) this.settings(flag === '1', Number(epoch))
    } catch {
      if (!signal.aborted) this.patch({ presence: null })
    }
    return null
  }

  start(sink: GmRevealSink | null = null, budget = { retryAt: 0 }): () => void {
    this.readBudget = budget
    this.monitor.start()
    const controller = new AbortController()
    this.controller = controller
    const transport = startGmProjection(this.campaign, this.session, this.fetchImpl, sink, {
      reserve: () => ++this.nextRead,
      apply: (picture, previous, read, offset) => {
        if (picture.audio !== previous?.audio && !this.accept(picture.audio, read, true)) return false
        if (picture.session) this.settings(picture.session.audio, picture.session.audio_epoch)
        if (picture.presence !== previous?.presence) this.patch({ presence: picture.presence })
        if (offset !== undefined) this.patch({ clockOffsetMs: offset })
        return true
      },
      poll: async (signal, fresh) => {
        const began = Date.now()
        let accepted = false
        const reply = await this.send('', undefined, signal, () => { accepted = true; fresh() })
        signal.throwIfAborted()
        if (!accepted) {
          if (reply.status === 404) return { kind: 'gone' }
          return [401, 403, 429].includes(reply.status) ? gmReadRefusal(reply) : null
        }
        const server = Date.parse(reply.headers.get('Date') ?? '')
        if (Number.isFinite(server)) this.patch({ clockOffsetMs: server + 500 - (began + Date.now()) / 2 })
        return this.readPresence(signal)
      },
      disconnect: () => this.patch({ connected: false, presence: null }),
      expire: () => { this.patch({ connected: false, presence: null }); this.monitor.expire() },
      clear: () => {
        this.latestRead = ++this.nextRead
        this.patch({ frames: [], connected: false, presence: null })
      },
    }, budget)
    let inheritedStops = this.courier.status(this.account, this.path).pendingStops > 0
    const syncStops = () => {
      const { pendingStops, retrying, disabling } = this.courier.status(this.account, this.path)
      this.patch({ pendingStops, disabling, stopError: retrying ? 'Reconnecting to stop table audio…' : null })
      if (inheritedStops && !pendingStops) {
        inheritedStops = false
        transport.refresh()
      }
    }
    const unsubscribe = this.courier.subscribe(syncStops)
    syncStops()
    return () => {
      unsubscribe()
      transport.dispose()
      controller.abort()
      this.controller = null
      this.patch(EMPTY)
      this.monitor.dispose()
    }
  }

  private async send(action: string, body: CuePlayRequest | CueStopRequest | undefined, signal: AbortSignal,
    onAccepted?: () => void): Promise<Response> {
    const read = ++this.nextRead
    const fetchImpl = this.fetchImpl
    const reply = await fetchImpl(this.path + action, {
      method: body ? 'POST' : 'GET', credentials: 'include', cache: 'no-store',
      signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
      ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    })
    signal.throwIfAborted()
    if (reply.status === 401 && !onAccepted) notifyUnauthorized()
    if (!this.controller) return reply
    if (!reply.ok) {
      if (read >= this.latestRead) {
        if (reply.status === 401 || reply.status === 403 || reply.status === 404) {
          this.latestRead = read
          this.patch({ frames: [], connected: false, presence: null })
          if (!action && !onAccepted && reply.status === 404) window.dispatchEvent(new Event(SESSION_REFRESH_EVENT))
        } else if (!action) this.patch({ connected: false, presence: null })
      }
      return reply
    }
    const raw: unknown = await reply.json()
    signal.throwIfAborted()
    if (this.controller && this.accept(audioPair(raw, this.session), read, !!onAccepted)) onAccepted?.()
    return reply
  }

  private accept(frames: AudioFrame[], read: number, confirmsConnection: boolean): boolean {
    const old = this.state.frames[0]
    const next = frames[0]
    if (next.audio_epoch < this.settingsEpoch) return false
    if (!old && read < this.latestRead) return false
    if (old && next.gen < old.gen) return false
    if (old && next.gen === old.gen) {
      if (next.audio_epoch < old.audio_epoch) return false
      for (const [index, frame] of frames.entries()) {
        const previous = this.state.frames[index]
        if (frame.seq < previous.seq || (frame.seq === previous.seq && !previous.playing && frame.playing)) return false
      }
      if (next.audio_epoch === old.audio_epoch && read < this.latestRead &&
          frames.every((f, i) => f.seq === this.state.frames[i].seq)) return false
    }
    this.latestRead = Math.max(read, this.latestRead)
    this.patch({ frames, connected: confirmsConnection || this.state.connected })
    return true
  }

  async play(cueId: string, loop: boolean, retry = false): Promise<void> {
    const signal = this.controller?.signal
    const { frames, connected, pendingPlay, pendingStops, failedPlay } = this.state
    if (!signal || !connected || pendingPlay || pendingStops || !frames.length || this.state.audioEnabled === false) return
    const body: CuePlayRequest = retry && failedPlay?.cue_id === cueId ? failedPlay : {
      schema_version: CONTRACT_VERSION, command_id: mintCommandId(), cue_id: cueId, loop,
      audio_epoch: Math.max(this.settingsEpoch, frames[0].audio_epoch),
    }
    const stops = this.stopRevision
    this.patch({ pendingPlay: true, failedPlay: null, stopError: null })
    try {
      const { status } = await this.send('/play', body, signal)
      if (status >= 400 && stops === this.stopRevision) {
        this.patch({ failedPlay: status === 409 ? null : body, stopError: status === 409 ? 'Table audio changed. Check the live cues before playing again.' : null })
        if (status === 409 && Date.now() >= this.readBudget.retryAt) await this.send('', undefined, signal)
      }
    } catch {
      if (!signal.aborted && stops === this.stopRevision) this.patch({ failedPlay: body })
    } finally {
      if (!signal.aborted) this.patch({ pendingPlay: false })
    }
  }

  async setEnabled(enabled: boolean): Promise<boolean> {
    const signal = this.controller?.signal
    const head = this.state.frames[0]
    if (!signal || (enabled && (this.state.pendingStops || this.state.enabling || !head || !this.state.connected))) return false
    const intent = ++this.settingIntent
    this.patch({ enabling: enabled, settingError: null })
    const deliver = async (id: string, delivery: AbortSignal) => {
      const fetchImpl = this.fetchImpl
      const reply = await fetchImpl(this.path + '/settings', {
        method: 'POST', credentials: 'include', cache: 'no-store',
        signal: AbortSignal.any([delivery, AbortSignal.timeout(10000)]), headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ schema_version: CONTRACT_VERSION, command_id: id, enabled,
          ...(enabled ? { audio_epoch: Math.max(this.settingsEpoch, head.audio_epoch) } : {}) }),
      })
      if (reply.status === 401 && !delivery.aborted) notifyUnauthorized()
      if (reply.ok) {
        const answer = AudioSettingsAnswerSchema.parse(await reply.json())
        if (!delivery.aborted && !signal.aborted && intent === this.settingIntent) {
          this.settings(answer.enabled, answer.audio_epoch)
          window.dispatchEvent(new Event(SESSION_REFRESH_EVENT))
          if (Date.now() >= this.readBudget.retryAt) void this.send('', undefined, signal).catch(() => {})
        }
      }
      return reply
    }
    try {
      const ok = enabled ? (await deliver(mintCommandId(), signal)).ok
        : await this.courier.disable(this.account, this.path, deliver) === 'acknowledged'
      if (!ok && !signal.aborted && intent === this.settingIntent) this.patch({ settingError: 'Couldn’t change table audio. Check the session and try again.' })
      return ok
    } catch {
      if (!signal.aborted && intent === this.settingIntent) this.patch({ settingError: 'Couldn’t confirm the change. Check the session and try again.' })
      return false
    } finally {
      if (!signal.aborted && intent === this.settingIntent) this.patch({ enabling: false })
    }
  }

  async stop(cueId: string | null): Promise<void> {
    const signal = this.controller?.signal
    if (!signal) return
    const revision = ++this.stopRevision
    this.patch({ failedPlay: null, stopError: null })
    const result = await this.courier.send(this.account, this.path, cueId, (body, delivery) => this.send('/stop', body, delivery))
    if (!signal.aborted && revision === this.stopRevision && result === 'failed') {
      this.patch({ stopError: "Couldn't confirm Stop. Check the live session." })
    }
  }
}

const Context = createContext<CuePlayback | null>(null)
const idleSnapshot = () => EMPTY
const idleSubscribe = () => () => {}

export function CuePlaybackProvider({ children }: { children: ReactNode }) {
  const account = useContext(CurrentUserContext)?.user.id ?? ''
  const live = useTableSession().liveSession
  const { cueMediaEnabled: allowed, cueCapabilityChecked } = useLibraryPanel()
  const scope = useCampaign().scope
  const sink = useGmRevealSink()
  const campaign = scope?.campaignId === live?.campaignId ? live?.campaignId : undefined
  const session = live?.sessionId
  const scopeKey = scope?.key
  const budget = useMemo(() => account ? { retryAt: 0 } : null, [account])
  const playback = useMemo(() => allowed && scopeKey && campaign && session ? new CuePlayback(campaign, session, fetch, account, cueStops) : null,
    [allowed, scopeKey, campaign, session, account])
  useEffect(() => {
    if (!campaign || !session || !sink || !budget || !cueCapabilityChecked) return
    if (playback) return playback.start(sink, budget)
    return startGmProjection(campaign, session, fetch, sink, null, budget).dispose
  }, [playback, campaign, session, sink, budget, cueCapabilityChecked])
  return <Context.Provider value={playback}>{children}</Context.Provider>
}

// eslint-disable-next-line react-refresh/only-export-components -- hook shares the provider's store
export function useCuePlayback() {
  const playback = useContext(Context)
  const state = useSyncExternalStore(playback?.subscribe ?? idleSubscribe, playback?.snapshot ?? idleSnapshot)
  return { playback, ...state }
}

export function LiveCueControls({ ref, namedItemRef }: { ref?: Ref<HTMLElement>; namedItemRef?: RefCallback<HTMLElement> }) {
  const { playback, frames, connected, stopError, presence } = useCuePlayback()
  if (!playback) return null
  const slots = frames.flatMap(({ slot, playing }) => playing
    ? [{ slot, cueId: playing.cue_id, title: playing.title, loop: playing.loop }] : [])
  return <>
    <AudioLiveStrip ref={ref} namedItemRef={namedItemRef} slots={slots} presence={presence ?? undefined}
      connection={connected ? 'connected' : 'reconnecting'}
      onStopSlot={(_slot, cueId) => { void playback.stop(cueId) }}
      onStopAll={() => void playback.stop(null)} />
    {stopError && <p role="alert">{stopError}</p>}
  </>
}
