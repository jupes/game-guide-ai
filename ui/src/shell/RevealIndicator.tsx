/**
 * RevealIndicator -- the one workspace indicator that lists every live projection
 * (agent-forge-harness-1kg.7.3 PR-2; REVEAL-14, REVEAL-13, REVEAL-16, REVEAL-8, X-9).
 *
 * It lives in the AppHeader row, so it is on screen in every channel and on every layout. It reads
 * `useReveals()`, the same store the canvas header reads, so chat and canvas agree by construction.
 * `Revealed · Ondrey (table) · +1 more` opens a list of every projection with its title; Stop is always
 * its own button (`Stop all (n)`, and one per row), sent at once and never confirmed by a dialog (X-3).
 *
 * In the GM channel a listed projection opens THAT document's sheet, without swapping the canvas. In
 * Sage, Spell and Rules it is Stop-only: a listed projection takes the GM back to the GM channel
 * instead, and `Update…` is not offered, so no reveal can be widened from outside it (X-9, AE-82).
 *
 * It stays operable above any modal: the shell leaves it out of what it makes `inert`, and its CSS
 * lifts it above the dialogs' scrims. A title is GM-private text (X-7): rendered, never stored.
 */

import * as React from 'react'
import { REVEAL_COPY } from '../gm/revealCopy'
import { projectionSummary, revealProjections, type Projection } from '../gm/revealPresentation'
import { useAppNav } from './AppNav'
import { useCanvasState, useWorkbenchActive } from './canvasContext'
import { useReveals } from './revealContext'
import { STOP_ALL } from './revealStop'
import { useCuePlayback } from './cuePlayback'
import { kindSummary, presenceSentence } from '../gm/audioHelpers'
import './RevealIndicator.css'

export interface RevealIndicatorProps {
  readonly compactLive?: boolean
  readonly imageOpen?: boolean
  readonly namedItemRef?: React.RefCallback<HTMLElement>
  /** Where focus goes when the indicator goes away while it holds focus (the last Stop was pressed). */
  readonly fallbackFocus?: () => void
}

export function RevealIndicator({ fallbackFocus, namedItemRef, compactLive = false, imageOpen = false }: RevealIndicatorProps): React.JSX.Element | null {
  const audio = useCuePlayback()
  const reveals = useReveals()
  const projections = React.useMemo(
    () => revealProjections(reveals.status === 'live' ? reveals.state : null, reveals.titles, reveals.seats ?? []),
    [reveals.status, reveals.state, reveals.titles, reveals.seats],
  )
  const unknown = reveals.status === 'unknown'
  const audioInIndicator = (compactLive || imageOpen) && audio.playback !== null
  const audioVisible = audioInIndicator && (!audio.connected || audio.stopError !== null || audio.frames.some((frame) => frame.playing))
  const unresolvedStop = reveals.stopping.size > 0 || (audioInIndicator && audio.pendingStops > 0)
  if (!audioVisible && !unknown && !unresolvedStop && (reveals.status !== 'live' || projections.length === 0)) return null
  return <IndicatorBody projections={projections} unknown={unknown} fallbackFocus={fallbackFocus}
    imageOpen={imageOpen} audio={audioInIndicator ? audio : null} namedItemRef={namedItemRef} />
}

interface IndicatorBodyProps {
  readonly audio: ReturnType<typeof useCuePlayback> | null
  readonly projections: readonly Projection[]
  readonly unknown: boolean
  readonly imageOpen: boolean
  readonly fallbackFocus: (() => void) | undefined
  readonly namedItemRef: RevealIndicatorProps['namedItemRef']
}

function IndicatorBody({ projections, unknown, fallbackFocus, namedItemRef, audio, imageOpen }: IndicatorBodyProps): React.JSX.Element {
  const reveals = useReveals()
  const { setMode } = useAppNav()
  const inGm = useWorkbenchActive()
  const { doc } = useCanvasState()
  const [open, setOpen] = React.useState(false)
  const listId = React.useId()
  const rootRef = React.useRef<HTMLDivElement>(null)
  const toggleRef = React.useRef<HTMLButtonElement>(null)
  const bindToggle = React.useCallback((node: HTMLButtonElement | null) => {
    toggleRef.current = node
    const detach = namedItemRef?.(node)
    if (detach) return () => {
      toggleRef.current = null
      detach()
    }
  }, [namedItemRef])
  const fallbackRef = React.useRef(fallbackFocus)
  React.useLayoutEffect(() => {
    fallbackRef.current = fallbackFocus
  })

  // If the last Stop removes the indicator while it holds focus, focus must not fall to <body>.
  React.useLayoutEffect(() => {
    const node = rootRef.current
    return () => {
      if (node?.contains(document.activeElement) === true) fallbackRef.current?.()
    }
  }, [])

  // A press outside the list closes it, moving no focus.
  React.useEffect(() => {
    if (!open) return undefined
    const away = (event: PointerEvent): void => {
      if (event.target instanceof Node && rootRef.current?.contains(event.target) !== true) setOpen(false)
    }
    document.addEventListener('pointerdown', away)
    return () => document.removeEventListener('pointerdown', away)
  }, [open])

  const canvasDocument = doc.kind === 'open' ? doc.document.document_id : null
  const stopping = (documentId: string): boolean => reveals.stopping.has(documentId) || reveals.stopping.has(STOP_ALL)
  const anyStopping = reveals.stopping.size > 0
  const stale = projections.find((entry) => entry.staleText)
  const cues = audio?.connected ? audio.frames.flatMap(({ slot, playing }) => playing ? [{ slot, ...playing }] : []) : []
  const count = cues.length + projections.length
  const combined = audio !== null || imageOpen
  const reconnecting = unknown || (audio !== null && !audio.connected)
  const pending = anyStopping || (audio?.pendingStops ?? 0) > 0
  const revealStopFailed = reveals.stopFailed && (unknown || projections.length > 0 || anyStopping)
  const hasUnconfirmedStop = revealStopFailed || Boolean(audio?.stopError)
  let liveSummary = `${count} live`
  if (reconnecting) liveSummary = 'Reconnecting…'
  else if (count === 0 && hasUnconfirmedStop) liveSummary = 'Stop unconfirmed'
  else if (count === 0 && pending) liveSummary = REVEAL_COPY.stopping

  function openSheet(documentId: string, opener: Element): void {
    // The opener is the control pressed, so focus returns to it when the sheet closes.
    setOpen(false)
    reveals.openSheet(documentId, opener, canvasDocument)
  }

  function choose(entry: Projection, opener: Element): void {
    // X-9: outside the GM channel a projection can only take the GM back; nothing is opened from here.
    if (inGm) openSheet(entry.documentId, opener)
    else {
      setOpen(false)
      setMode('gm')
    }
  }

  function stopOne(entry: Projection): void {
    reveals.stop(entry.documentId, entry.title)
    // The row goes when the Stop lands: keep focus on something that stays.
    toggleRef.current?.focus()
  }

  function onKeyDown(event: React.KeyboardEvent<HTMLDivElement>): void {
    if (event.key !== 'Escape' || !open) return
    // Handled here, so the shell's document-level drawer Escape never acts as well.
    event.preventDefault()
    setOpen(false)
    toggleRef.current?.focus()
  }

  return (
    <div
      ref={rootRef}
      className="reveal-indicator"
      role="group"
      tabIndex={-1}
      aria-label={combined ? 'Live at the table' : REVEAL_COPY.indicatorLabel}
      data-state={unknown ? 'unknown' : 'live'}
      data-mode={inGm && !imageOpen ? undefined : 'stop-only'}
      onKeyDown={onKeyDown}
    >
      {!combined && (unknown || count === 0) ? (
        <span className="reveal-indicator__text">{unknown ? REVEAL_COPY.indicatorUnknown : liveSummary}</span>
      ) : (
        <button
          ref={bindToggle}
          type="button"
          className="reveal-indicator__summary"
          aria-expanded={open}
          aria-controls={listId}
          onClick={() => setOpen((value) => !value)}
        >
          <span className="material-symbols-rounded reveal-indicator__icon" aria-hidden="true">
            visibility
          </span>
          <span className="reveal-indicator__text">{combined ? liveSummary : projectionSummary(projections)}</span>
        </button>
      )}

      {!combined && !unknown && stale !== undefined && (
        <span className="reveal-indicator__note">{REVEAL_COPY.earlierVersionShort}</span>
      )}
      {!combined && !unknown && stale !== undefined && inGm && !imageOpen && (
        <button
          key={stale.documentId}
          ref={namedItemRef}
          type="button"
          className="reveal-indicator__button"
          onClick={(event) => openSheet(stale.documentId, event.currentTarget)}
        >
          {REVEAL_COPY.updateEllipsis}
        </button>
      )}
      {anyStopping && reveals.stopFailed && <span className="reveal-indicator__note" data-tone="error">{REVEAL_COPY.stopFailedShort}</span>}
      {imageOpen && !anyStopping && revealStopFailed &&
        <span className="reveal-indicator__note" data-tone="error">Couldn’t confirm Stop. The table may still be showing this.</span>}
      {imageOpen && count > 0 && pending && !hasUnconfirmedStop && <span className="reveal-indicator__note">{REVEAL_COPY.stopping}</span>}
      {audio?.stopError && <span role="status" className="reveal-indicator__note" data-tone="error">{audio.stopError}</span>}

      <button
        type="button"
        className="reveal-indicator__button reveal-indicator__button--stop reveal-indicator__stop-all"
        onClick={() => {
          reveals.stop(STOP_ALL, REVEAL_COPY.everything)
          void audio?.playback?.stop(null)
        }}
      >
        {REVEAL_COPY.stopAll(unknown || combined || count === 0 ? null : projections.length)}
      </button>

      {open && (!unknown || combined) && (
        <ul id={listId} className="reveal-indicator__list" aria-label={combined ? 'Live reveals and sounds' : REVEAL_COPY.indicatorListLabel}>
          {audio?.presence && cues.length > 0 && <li className="reveal-indicator__row">{presenceSentence(audio.presence)}</li>}
          {cues.map((cue) => (
            <li key={`${cue.slot}:${cue.cue_id}`} ref={namedItemRef} className="reveal-indicator__row">
              <span className="reveal-indicator__open">{cue.title} · {kindSummary(cue.slot, cue.loop)}</span>
              <button type="button" className="reveal-indicator__button reveal-indicator__button--stop"
                aria-label={`Stop ${cue.title}`} onClick={() => {
                  void audio?.playback?.stop(cue.cue_id)
                  toggleRef.current?.focus()
                }}>Stop</button>
            </li>
          ))}
          {projections.map((entry) => (
            <li key={entry.documentId} ref={namedItemRef} className="reveal-indicator__row">
              {imageOpen ? <span className="reveal-indicator__open">{`${entry.title} (${entry.who})`}</span> : <button
                type="button"
                className="reveal-indicator__button reveal-indicator__open"
                aria-label={inGm ? undefined : REVEAL_COPY.goToGm(`${entry.title} (${entry.who})`)}
                onClick={(event) => choose(entry, event.currentTarget)}
              >
                {`${entry.title} (${entry.who})`}
              </button>}
              {entry.staleText && <span className="reveal-indicator__note">{REVEAL_COPY.earlierVersionShort}</span>}
              {entry.waiting && <span className="reveal-indicator__note">{REVEAL_COPY.waitingNote}</span>}
              {stopping(entry.documentId) && !reveals.stopFailed && <span className="reveal-indicator__note">{REVEAL_COPY.stopping}</span>}
              <button
                type="button"
                className="reveal-indicator__button reveal-indicator__button--stop"
                aria-label={REVEAL_COPY.stopShowingTitle(entry.title)}
                onClick={() => stopOne(entry)}
              >
                {REVEAL_COPY.stopShort}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
