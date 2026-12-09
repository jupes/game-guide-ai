/**
 * GmThread — the GM channel's transcript in three lanes (1kg.3.4).
 *
 *  1. **Narration.** The signed-in GM's turn is a `ChatMessage` in the narration
 *     role. A tool turn is its brief with the tool's label as a badge, and an
 *     empty optional brief is the tool's blurb in italics (RAIL-9).
 *  2. **Players.** v1 has no player or table turns (E-5, NG-12), so nothing
 *     renders on the player lane in this channel.
 *  3. **The assistant**, directly beneath the turn that asked. A tool entry is
 *     an `AssistantLane`, hydrated, so a stored `working` run is RAIL-21's
 *     `Checking on…` and never re-runs — unless it is a run this client is
 *     watching (a turn with `live`, from `pendingWork.ts`, 1kg.3.5): then it
 *     is RAIL-15's working lane, or RAIL-21's checking once `lost`. The thread
 *     still passes no lane actions (1kg.4.5). A plain turn is answered here too
 *     (RAIL-14): prose in the lane's sans, cards compact, citations compact, and
 *     the creative disclaimer kept.
 *
 * Each exchange is one element, turn first and outcome second, and nothing is
 * reordered by CSS — so the reading order a screen reader follows is the order
 * on screen. The lanes carry no live region of their own for a plain turn: the
 * pane announces a turn's start and its arrival on its one live region
 * (agent-forge-harness-ekf).
 *
 * It renders a `GmTurn[]` and nothing else, so a live turn and its reload are
 * drawn by the same code (`gmTimeline.ts`).
 *
 * **Load earlier** (1kg.3.6) is the one control this component owns outright:
 * a button at the top of the thread, present only while `hasEarlier` is true.
 * It fetches nothing itself — `ChatPane` owns `useGmTimeline` and wires its
 * `loadEarlier`/`loadingEarlier`/`earlierError` straight through as props.
 * When the last page lands and the control goes, keyboard focus moves to the
 * first exchange that arrived (tabIndex -1), as VersionList's Load more does
 * (1kg.3.7). Only a keyboard press scrolls to it; otherwise the reader's place,
 * which ChatPane holds still as the older turns arrive, stays where it is.
 *
 * **Session dividers** (1kg.3.5) are drawn between exchanges, never inside
 * one: a line of visible text with the boundary's `<time>`, between two
 * decorative rules. A divider is text, not a widget (I-11): no
 * `role="separator"` (its children would become presentational and hide the
 * label from assistive technology), no live region (a hydrated divider is not
 * news, A-29), and not in the Tab order. It takes `tabIndex={-1}` only so
 * Load earlier's hand-off above can land on it when it is the first item.
 */

import * as React from 'react'
import { Button } from '../ds/Button'
import { ChatMessage } from '../ds/ChatMessage'
import { DiceRoll } from '../ds/DiceRoll'
import { SpellCard } from '../ds/SpellCard'
import { StatBlockCard } from '../ds/StatBlockCard'
import { SourceList } from '../components/SourceList'
import { SuggestionCards } from '../components/SuggestionCards'
import { preferredStatBlockDensity } from '../responsePreferences'
import { parseDiceNotation } from '../shell/diceNotation'
import { AssistantLane, type AssistantLaneProps } from './AssistantLane'
import { AssistantDocumentLink } from './AssistantDocumentLink'
import { AssistantText } from './AssistantText'
import { toSpellCardProps, toStatBlockCardProps } from './adapters'
import { recoverAssistantEdit } from './documentApi'
import type { ChatMode } from '../api'
import type { DocumentLink, EditInvocation } from './contracts'
import type { EditAction } from './SelectionBar'
import { DIVIDER_COPY, formatDividerTime } from './gmTimeline'
import { CuePreview } from './CuePreview'
import { ThreadImageCard } from './ThreadImageCard'
import { CUE_REMOVED_EVENT, readCue } from './cueApi'
import type { Cue } from './contracts'
import type { AnswerState, DividerTurn, ExchangeTurn, GmTurn, LaneAnswer } from './gmTimeline'
import { LANE_ACTION_LABEL, LANE_COPY, documentLinkMeta } from './laneState'
import { toolById } from './registry'
import './AssistantLane.css'
import './GmThread.css'

/** The narration lane speaks for whoever is signed in. */
const GM_AUTHOR = 'You'
/** Today's wording, unchanged: a creative answer is labelled, never passed off as grounded. */
const CREATIVE_NOTICE = '✦ Creative — may include invented content not drawn from the sources.'
/** A plain turn's working line, in the pane's words — and what the pane
 * announces when a GM turn starts, since this lane carries no live region. */
export const PENDING_LABEL = 'Consulting the tomes…'

/** The default for a standalone mount with no canvas to open into. The shell's ChatPane
 * passes `onOpenDocument` (1kg.6.3), which opens the document in the Workbench canvas. */
const noCanvas = (): void => {}

const selectionInstructions: Record<EditAction, string> = {
  rewrite: 'Rewrite selected text',
  shorter: 'Shorten selected text',
  darker: 'Make selected text darker',
}

export interface GmThreadProps {
  turns: readonly GmTurn[]
  chatActions?: (turn: Extract<GmTurn, { kind: 'chat' }>, kind: 'prompt' | 'answer') => React.ReactNode
  campaignId?: string
  mediaScope?: AssistantLaneProps['mediaScope']
  /** CANVAS-3: Open in canvas. */
  onOpenDocument?: (link: DocumentLink) => void
  onEditStatus?: (invocation: EditInvocation) => void
  editAgain?: { documentId: string; onPress: () => void }
  onRetryEdit?: (turn: Extract<ExchangeTurn, { kind: 'edit' }>) => Promise<string | null>
  toolLaneProps?: (turn: Extract<GmTurn, { kind: 'tool' }>) => Partial<Pick<AssistantLaneProps,
    'onArmSuggestion' | 'onRetry' | 'onCancel' | 'onCheckAgain' | 'onEditBrief' | 'onRunAgain' | 'availability'
    | 'campaignId' | 'bestiary'>>
  /** 1kg.3.6: an older page exists to walk to. Omitted (or false) draws no
   * control — a thread that fits in one page has nothing to load. */
  hasEarlier?: boolean
  /** A Load earlier walk is in flight. */
  loadingEarlier?: boolean
  /** A failed walk (§12.2). STATE-1: the thread above stays exactly as it was. */
  earlierError?: string | null
  onLoadEarlier?: (anchor: HTMLElement | null) => void
  /** 1kg.3.5: how a divider writes its time. Defaults to the reader's locale
   * (`formatDividerTime`); tests pin a zone and a locale. */
  formatTime?: (iso: string) => string
}

export function GmThread({
  turns,
  chatActions,
  campaignId,
  mediaScope,
  onOpenDocument,
  onEditStatus,
  editAgain,
  onRetryEdit,
  toolLaneProps,
  hasEarlier = false,
  loadingEarlier = false,
  earlierError = null,
  onLoadEarlier,
  formatTime = formatDividerTime,
}: GmThreadProps): React.JSX.Element {
  const buttonRef = React.useRef<HTMLButtonElement>(null)
  const firstExchangeRef = React.useRef<HTMLDivElement>(null)
  const nextAnchorRef = React.useRef<HTMLDivElement>(null)
  // Prepending a session start can replace the first end divider with one
  // span. Unknown rows without an entry ID also change keys on a prepend.
  const anchorIndex = turns.findIndex((turn, index) =>
    !turn.key.startsWith('unknown:') && !(index === 0 && turn.kind === 'divider' && turn.boundary === 'end'))
  // 1kg.3.7, VersionList's hand-off: a press made here, whether its walk has
  // been seen in flight (so focus moves only once that walk settles), and
  // whether the keyboard made it.
  const press = React.useRef<{ stage: 'pressed' | 'loading'; byKeyboard: boolean } | null>(null)

  React.useEffect(() => {
    const pressed = press.current
    if (pressed === null) return
    if (loadingEarlier) {
      press.current = { ...pressed, stage: 'loading' }
      return
    }
    if (pressed.stage !== 'loading') return
    press.current = null
    // Only focus the walk left nowhere — the control unmounted with the last
    // page, or a browser dropped it off the disabled button — never focus the
    // reader has since put somewhere else.
    const active = document.activeElement
    if (active !== null && active !== document.body) return
    // focus() scrolls its target into view, and ChatPane has just held still
    // the content the reader was looking at (1kg.3.6), so the hand-off must
    // not scroll it away (PR #136 review H1). Back on the control, focus only
    // repairs a browser dropping it off the disabled button: it never scrolls.
    // On the first turn that arrived, it scrolls there for a keyboard press,
    // whose reader follows the focus ring, and not for a pointer press.
    if (hasEarlier) buttonRef.current?.focus({ preventScroll: true })
    else firstExchangeRef.current?.focus({ preventScroll: !pressed.byKeyboard })
  }, [loadingEarlier, hasEarlier, turns])

  const handleLoadEarlier = React.useCallback(
    (event: React.MouseEvent<HTMLButtonElement>) => {
      // A click made by Enter or Space counts no pointer clicks: detail is 0.
      press.current = { stage: 'pressed', byKeyboard: event.detail === 0 }
      onLoadEarlier?.(anchorIndex === 0 ? firstExchangeRef.current : nextAnchorRef.current)
    },
    [onLoadEarlier, anchorIndex],
  )

  return (
    <>
      {hasEarlier && onLoadEarlier && (
        <LoadEarlier loading={loadingEarlier} error={earlierError} onLoadEarlier={handleLoadEarlier} buttonRef={buttonRef} />
      )}
      {turns.map((turn, index) =>
        turn.kind === 'divider' ? (
          <Divider
            key={turn.key}
            turn={turn}
            formatTime={formatTime}
            ref={index === 0 ? firstExchangeRef : index === anchorIndex ? nextAnchorRef : undefined}
          />
        ) : (
          <div
            key={turn.key}
            className={turn.kind === 'chat' && chatActions ? 'gm-thread__exchange chat-action-host' : 'gm-thread__exchange'}
            tabIndex={-1}
            ref={index === 0 ? firstExchangeRef : index === anchorIndex ? nextAnchorRef : undefined}
          >
            <Narration turn={turn} />
            {turn.kind === 'chat' && chatActions?.(turn, 'prompt')}
            <Outcome turn={turn} onOpenDocument={onOpenDocument} onEditStatus={onEditStatus} editAgain={editAgain}
              onRetryEdit={onRetryEdit} toolLaneProps={toolLaneProps} campaignId={campaignId} mediaScope={mediaScope} />
            {turn.kind === 'chat' && chatActions?.(turn, 'answer')}
          </div>
        ),
      )}
    </>
  )
}

/**
 * The control at the top of the thread (1kg.3.6, ADR 12.2's GM-thread row):
 * continues the walk from the cursor `useGmTimeline` kept, prepending what it
 * finds above this control. It carries no live region of its own — starting
 * and finishing are announced once each on the pane's single announcer
 * (agent-forge-harness-ekf / agent-forge-harness-4oz), never by a second
 * `role="status"` here — and a failed walk leaves it in place as its own
 * retry (STATE-1, STATE-2): the same press resumes from the same cursor.
 */
function LoadEarlier({
  loading,
  error,
  onLoadEarlier,
  buttonRef,
}: {
  loading: boolean
  error: string | null
  onLoadEarlier: (event: React.MouseEvent<HTMLButtonElement>) => void
  buttonRef: React.Ref<HTMLButtonElement>
}): React.JSX.Element {
  return (
    <div className="gm-thread__load-earlier">
      {error !== null && <p className="gm-thread__load-earlier-error">{error}</p>}
      <button
        type="button"
        ref={buttonRef}
        className="gm-thread__load-earlier-button"
        onClick={onLoadEarlier}
        disabled={loading}
      >
        <span className="material-symbols-rounded" aria-hidden="true">
          {loading ? 'progress_activity' : 'expand_less'}
        </span>
        {loading ? 'Loading…' : 'Load earlier'}
      </button>
    </div>
  )
}

/**
 * A session boundary (1kg.3.5, I-10, I-11): the copy, then its `<time>`; a
 * quiet session's span reads "… to …" through a visually hidden word, never a
 * spoken dash. The rules are drawn with borders (they survive forced colours)
 * and are `aria-hidden`. `tabIndex={-1}`: reachable by Load earlier's hand-off
 * alone, never by Tab.
 */
function Divider({
  turn,
  formatTime,
  ref,
}: {
  turn: DividerTurn
  formatTime: (iso: string) => string
  ref?: React.Ref<HTMLDivElement>
}): React.JSX.Element {
  return (
    <div ref={ref} className="gm-thread__divider" data-boundary={turn.boundary} tabIndex={-1}>
      <span className="gm-thread__divider-rule" aria-hidden="true" />
      <p className="gm-thread__divider-label">
        {DIVIDER_COPY[turn.boundary]} <time dateTime={turn.at}>{formatTime(turn.at)}</time>
        {turn.boundary === 'span' && (
          <>
            {' '}
            <span aria-hidden="true">–</span>
            <span className="gm-thread__sr-only">to</span>{' '}
            <time dateTime={turn.endedAt}>{formatTime(turn.endedAt)}</time>
          </>
        )}
      </p>
      <span className="gm-thread__divider-rule" aria-hidden="true" />
    </div>
  )
}

function Narration({ turn }: { turn: ExchangeTurn }): React.JSX.Element | null {
  if (turn.kind === 'chat') {
    return turn.prompt === null ? null : <ChatMessage role="dm" author={GM_AUTHOR}>{turn.prompt}</ChatMessage>
  }
  if (turn.kind === 'edit') {
    const { instruction } = turn
    return (
      <ChatMessage role="dm" author={GM_AUTHOR}>
        <span className="gm-thread__tool">Edit</span>{' '}
        {instruction.kind === 'text' ? instruction.text : selectionInstructions[instruction.action]}
      </ChatMessage>
    )
  }
  if (turn.kind !== 'tool') return null
  // X-8: an id this bundle does not know gets no badge rather than a borrowed one.
  const tool = toolById(turn.invocation.tool_id)
  return (
    <ChatMessage role="dm" author={GM_AUTHOR}>
      {tool && <span className="gm-thread__tool">{tool.label}</span>}{' '}
      {turn.brief.trim() !== '' ? turn.brief : tool && <em>{tool.blurb}</em>}
    </ChatMessage>
  )
}

function Outcome({
  turn,
  onOpenDocument,
  onEditStatus,
  editAgain,
  onRetryEdit,
  toolLaneProps,
  campaignId,
  mediaScope,
}: {
  turn: ExchangeTurn
  onOpenDocument?: (link: DocumentLink) => void
  onEditStatus?: (invocation: EditInvocation) => void
  editAgain?: GmThreadProps['editAgain']
  onRetryEdit?: GmThreadProps['onRetryEdit']
  toolLaneProps?: GmThreadProps['toolLaneProps']
  campaignId?: string
  mediaScope?: AssistantLaneProps['mediaScope']
}): React.JSX.Element | null {
  switch (turn.kind) {
    case 'chat':
      return <AnswerLane answer={turn.answer} mode={turn.mode} />
    case 'tool':
      // 1kg.3.5: a run the pending-work model holds is watched (RAIL-15's
      // working lane, or RAIL-21's checking once lost); any other is hydrated.
      return (
        <AssistantLane
          invocation={turn.invocation}
          hydrated={turn.live === undefined}
          lost={turn.live?.lost === true}
          sourceEntryId={turn.entryId}
          onOpenDocument={onOpenDocument ?? noCanvas}
          campaignId={campaignId}
          mediaScope={mediaScope}
          {...toolLaneProps?.(turn)}
        />
      )
    case 'unreadable':
      return <AssistantLane invocation={null} onOpenDocument={onOpenDocument ?? noCanvas} />
    case 'edit':
      return <EditOutcome key={`${campaignId ?? ''}:${turn.invocation.invocation_id}`}
        turn={turn} campaignId={campaignId} onOpenDocument={onOpenDocument} onEditStatus={onEditStatus}
        onRetryEdit={onRetryEdit}
        onEditAgain={editAgain?.documentId === turn.document.document_id ? editAgain.onPress : undefined} />
    case 'attached_image':
      return <ChatMessage role="dm" author="You · attached">
        {campaignId
          ? <ThreadImageCard key={turn.key} campaignId={campaignId} assetId={turn.assetId} use={turn.use}
              scope={mediaScope} entryId={turn.entryId} onOpen={onOpenDocument ?? noCanvas} />
          : <p>This image is unavailable.</p>}
      </ChatMessage>
    case 'attached_cue':
      return (
        <div className="gm-thread__attached-cue">
          <ChatMessage role="dm" author="You · attached">
            <span className="gm-thread__tool">AUDIO CUE</span>
            {campaignId
              ? <AttachedCueCard key={campaignId} campaignId={campaignId} cueId={turn.cueId} />
              : <p>This audio cue is unavailable.</p>}
          </ChatMessage>
        </div>
      )
  }
}

function savedEditStatus(invocation: EditInvocation): { state: string; message: string } {
  switch (invocation.status) {
    case 'done':
      return { state: 'done', message: 'No changes were needed' }
    case 'cancelled':
      return { state: 'cancelled', message: LANE_COPY.cancelled }
    case 'working':
      return { state: 'checking', message: 'No final result has been saved yet.' }
    case 'failed':
      return { state: 'error', message: invocation.error?.message ?? "The assistant couldn't finish the edit." }
  }
}

function EditOutcome({ turn, campaignId, onOpenDocument, onEditStatus, onEditAgain, onRetryEdit }: {
  turn: Extract<ExchangeTurn, { kind: 'edit' }>
  campaignId?: string
  onOpenDocument?: (link: DocumentLink) => void
  onEditStatus?: (invocation: EditInvocation) => void
  onEditAgain?: () => void
  onRetryEdit?: GmThreadProps['onRetryEdit']
}): React.JSX.Element {
  const [checked, setChecked] = React.useState<EditInvocation | null>(null)
  const [workingAction, setWorkingAction] = React.useState<'check' | 'cancel' | null>(null)
  const [feedback, setFeedback] = React.useState<string | null>(null)
  const [retrying, setRetrying] = React.useState(false)
  const [retryFeedback, setRetryFeedback] = React.useState<string | null>(null)
  const request = React.useRef<AbortController | null>(null)
  const actionGroup = React.useRef<HTMLDivElement>(null)
  const cancelButton = React.useRef<HTMLButtonElement>(null)
  const heading = React.useRef<HTMLDivElement>(null)
  const recoverFocus = React.useRef(false)
  const retryPending = React.useRef(false)
  const retryFocus = React.useRef<{ origin: Element | null; owned: boolean } | null>(null)

  const invocation = turn.invocation.status === 'working' && checked !== null && checked.attempt >= turn.invocation.attempt
    ? checked : turn.invocation
  const allowRecovery = campaignId !== undefined && turn.invocation.status === 'working'
  const changed = invocation.result?.outcome === 'changed' ? invocation.result : null
  const { state, message } = savedEditStatus(invocation)
  const savedMessage = invocation.status === 'working' && turn.transport === 'sending'
    ? 'Assistant is editing…'
    : invocation.status === 'working' && turn.transport === 'lost'
      ? 'Could not confirm the result. Check the current status.' : message
  const liveMessage = workingAction === 'check' ? 'Checking edit status…'
    : workingAction === 'cancel' ? 'Requesting cancellation…'
    : feedback ?? (invocation.cancel_requested && invocation.status === 'working' ? 'Cancellation requested.' : savedMessage)

  React.useEffect(() => () => request.current?.abort(), [])
  React.useLayoutEffect(() => {
    const active = document.activeElement
    const startedRetry = invocation.status === 'working' ? retryFocus.current : null
    if (startedRetry !== null) {
      retryFocus.current = null
      if (active === null || active === document.body || active === startedRetry.origin) {
        if (startedRetry.owned) heading.current?.focus({ preventScroll: true })
        actionGroup.current?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
      }
    } else if (recoverFocus.current && (active === null || active === document.body)) heading.current?.focus()
    recoverFocus.current = false
  })

  async function retry(): Promise<void> {
    if (onRetryEdit === undefined || retryPending.current) return
    retryPending.current = true
    const origin = document.activeElement
    retryFocus.current = { origin, owned: actionGroup.current?.contains(origin) === true }
    setRetrying(true)
    setRetryFeedback(null)
    setFeedback(null)
    try {
      setRetryFeedback(await onRetryEdit({ ...turn, invocation }))
    } finally {
      retryPending.current = false
      retryFocus.current = null
      setRetrying(false)
    }
  }

  async function recover(action: 'check' | 'cancel'): Promise<void> {
    if (!campaignId || request.current || invocation.status !== 'working'
        || (action === 'cancel' && invocation.cancel_requested)) return
    const pending = new AbortController()
    request.current = pending
    setWorkingAction(action)
    setFeedback(null)
    const result = await recoverAssistantEdit(campaignId, turn.document.document_id, invocation.invocation_id, action, pending.signal)
    if (pending.signal.aborted) return
    request.current = null
    setWorkingAction(null)
    if (result.kind !== 'ok') {
      if (result.kind === 'unavailable' && action === 'check' && turn.transport === 'lost') {
        recoverFocus.current = actionGroup.current?.contains(document.activeElement) === true
        onEditStatus?.({
          ...invocation, status: 'failed', error: { code: 'not_found', message: 'This edit is unavailable.', retryable: false },
        })
      }
      setFeedback(result.kind === 'unavailable' ? 'This edit is unavailable.'
        : action === 'cancel' ? 'Could not confirm the cancellation. Check the current status.'
          : 'Could not check the edit status. Try again.')
      return
    }
    const active = document.activeElement
    const next = result.invocation
    if (next.attempt < invocation.attempt && turn.transport === 'sending') {
      setFeedback('The retry has not been confirmed yet. Check again.')
      return
    }
    recoverFocus.current = next.status !== 'working'
      ? actionGroup.current?.contains(active) === true
      : next.cancel_requested && active === cancelButton.current
    setChecked(next)
    onEditStatus?.(next)
    if (next.status === 'working' && !next.cancel_requested) setFeedback('The assistant edit is still in progress.')
  }

  const title = <p className="assistant-lane__note gm-thread__edit-title">{turn.document.title}</p>
  return (
    <LaneFrame state={state} badge={changed ? `EDIT · v${changed.version_number}` : 'EDIT'}
      headingRef={heading}>
      {!changed && title}
      {invocation.status === 'done' && invocation.cancel_requested
        && <p className="assistant-lane__note">{LANE_COPY.lateFinish}</p>}
      {(!changed || allowRecovery) && (
        <p role={allowRecovery ? 'status' : undefined}
          className={changed ? 'assistant-lane__sr-only' : 'assistant-lane__progress assistant-lane__status-text'}>
          {changed ? `Assistant edit saved as version ${changed.version_number}.` : liveMessage}
        </p>
      )}
      {changed && (
        <div className="assistant-lane__body">
          {changed.prose !== '' && <AssistantText source={changed.prose} />}
          {documentLinkMeta(turn.document) === null
            ? <p className="assistant-lane__placeholder">{LANE_COPY.newerVersion}</p>
            : onOpenDocument
              ? <AssistantDocumentLink link={turn.document} onOpen={onOpenDocument} />
              : title}
        </div>
      )}
      {allowRecovery && invocation.status === 'working' && (
        <div className="assistant-lane__actions" ref={actionGroup}>
          <Button variant="text" size="small" aria-disabled={workingAction !== null}
            onClick={() => void recover('check')}>{LANE_ACTION_LABEL['check-again']}</Button>
          {!invocation.cancel_requested && (
            <Button ref={cancelButton} variant="text" size="small" aria-disabled={workingAction !== null}
              onClick={() => void recover('cancel')}>{LANE_ACTION_LABEL.cancel}</Button>
          )}
        </div>
      )}
      {invocation.status === 'done' && onEditAgain && (
        <div className="assistant-lane__actions">
          <Button variant="text" size="small" onClick={onEditAgain}>Edit again</Button>
        </div>
      )}
      {invocation.status === 'failed' && invocation.error?.code === 'conflict' && invocation.error.retryable && onRetryEdit && (
        <div className="assistant-lane__actions" ref={actionGroup}>
          <Button variant="text" size="small" aria-disabled={retrying} onClick={() => void retry()}>
            {retrying ? 'Preparing retry…' : 'Try again'}
          </Button>
          {retryFeedback && <p role="status" className="assistant-lane__status-text">{retryFeedback}</p>}
        </div>
      )}
    </LaneFrame>
  )
}

function AttachedCueCard({ campaignId, cueId }: { campaignId: string; cueId: string }): React.JSX.Element {
  const [cue, setCue] = React.useState<Cue | null | undefined>()
  const [revision, refresh] = React.useReducer((value: number) => value + 1, 0)
  React.useEffect(() => {
    const abort = new AbortController()
    void readCue(campaignId, cueId, abort.signal, fetch).then(
      (found) => { if (!abort.signal.aborted) setCue(found) },
      () => { if (!abort.signal.aborted) setCue(null) },
    )
    const removed = (event: Event): void => {
      if (!(event instanceof CustomEvent) || event.detail !== cueId) return
      abort.abort()
      setCue(null)
    }
    window.addEventListener(CUE_REMOVED_EVENT, removed)
    window.addEventListener('focus', refresh)
    return () => {
      abort.abort()
      window.removeEventListener(CUE_REMOVED_EVENT, removed)
      window.removeEventListener('focus', refresh)
    }
  }, [campaignId, cueId, revision])
  if (cue === undefined) return <p>Loading audio cue…</p>
  if (cue === null) return <p>This audio cue is unavailable.</p>
  return <CuePreview cue={cue} fetchImpl={fetch} />
}

/** The lane's chrome, shared with `AssistantLane` through its stylesheet. */
function LaneFrame({ state, badge, children, headingRef }: {
  state: string
  badge?: string
  children: React.ReactNode
  headingRef?: React.Ref<HTMLDivElement>
}): React.JSX.Element {
  return (
    <div className="assistant-lane" data-state={state}>
      <div className="assistant-lane__header" ref={headingRef} tabIndex={headingRef ? -1 : undefined}>
        <span className="material-symbols-rounded assistant-lane__icon" aria-hidden="true">
          castle
        </span>
        <span className="assistant-lane__author">{LANE_COPY.author}</span>
        {badge && <span className="assistant-lane__tool gm-thread__edit-badge">{badge}</span>}
      </div>
      {children}
    </div>
  )
}

/** RAIL-14: a plain GM turn is answered, and the answer sits in the lane. */
function AnswerLane({ answer, mode }: { answer: AnswerState; mode: ChatMode }): React.JSX.Element | null {
  switch (answer.state) {
    case 'none':
      return null
    case 'pending':
      return (
        <LaneFrame state="working">
          <div className="assistant-lane__progress">
            <span className="assistant-lane__dots" aria-hidden="true">
              <span className="assistant-lane__dot" />
              <span className="assistant-lane__dot" />
              <span className="assistant-lane__dot" />
            </span>
            <span className="assistant-lane__status-text">{PENDING_LABEL}</span>
          </div>
        </LaneFrame>
      )
    case 'failed':
      return (
        <LaneFrame state="error">
          <div className="assistant-lane__progress">
            <span className="material-symbols-rounded assistant-lane__error-icon" aria-hidden="true">
              error
            </span>
            <span className="assistant-lane__status-text">{answer.message}</span>
          </div>
        </LaneFrame>
      )
    case 'answered':
      return (
        <LaneFrame state="done">
          <AnswerBody answer={answer.answer} mode={mode} />
        </LaneFrame>
      )
  }
}

/**
 * Prose, then what was lifted out of it, then the notice, then a spell's usage
 * suggestions (in `ChatPane`'s order, apart from the card so quoted rules stay
 * visibly verbatim), then the evidence — the order a GM reads, and the order
 * it is announced. `answerable` of `null` (not recorded) earns neither the
 * creative notice nor citations.
 *
 * agent-forge-harness-ffz (pr120 review L-3): the creative notice is the GM
 * channel's own wording for the GM's own improvisation — it does not fit a
 * Sage or Rules entry hydrated into this thread (a mode chip keeps the same
 * conversation, so those entries can land here too). Neither Sage nor Rules
 * shows any such notice for an unanswerable reply (ChatPane.tsx), so a
 * non-`gm` entry gets the same silent treatment here, matching `answerable
 * === null`'s "no claim either way" rather than mislabeling it as invented.
 */
function AnswerBody({ answer, mode }: { answer: LaneAnswer; mode: ChatMode }): React.JSX.Element {
  const grounded = answer.answerable === true
  const dice = grounded ? parseDiceNotation(answer.text) : null
  return (
    <div className="assistant-lane__body">
      {answer.text.trim() !== '' && <AssistantText source={answer.text} />}
      {answer.spell_content && <SpellCard {...toSpellCardProps(answer.spell_content)} density="compact" />}
      {answer.stat_block && (
        <StatBlockCard {...toStatBlockCardProps(answer.stat_block)} density={preferredStatBlockDensity('compact')} />
      )}
      {mode === 'gm' && answer.answerable === false && <p className="gm-thread__creative">{CREATIVE_NOTICE}</p>}
      {dice && (
        <div className="gm-thread__dice">
          <DiceRoll die={dice.die} value={dice.value} modifier={dice.modifier} />
        </div>
      )}
      <SuggestionCards suggestions={answer.suggestions} />
      {grounded && answer.sources !== null && answer.sources.length > 0 && (
        <div className="gm-thread__sources">
          <SourceList sources={answer.sources} />
        </div>
      )}
    </div>
  )
}
