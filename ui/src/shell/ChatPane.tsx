/**
 * ChatPane — Mode-aware chat interface.
 *
 * Integrates useChat with the AppNav context to provide a fully-connected
 * conversation UI. Renders message history, a composer, and an export button.
 */

import * as React from 'react'
import { ChatMessage } from '../ds/ChatMessage'
import { TextField } from '../ds/TextField'
import { IconButton } from '../ds/IconButton'
import { Card } from '../ds/Card'
import { Chip } from '../ds/Chip'
import { DiceRoll } from '../ds/DiceRoll'
import { SpellCard } from '../ds/SpellCard'
import { StatBlockCard } from '../ds/StatBlockCard'
import { SourceList } from '../components/SourceList'
import { SuggestionCards } from '../components/SuggestionCards'
import { Markdown } from '../components/Markdown'
import { CHAT_TEXT_MAX_CHARS, CONTRACT_VERSION, codePointLength, type DocumentLink } from '../gm/contracts'
import { useChat } from '../useChat'
import { toExchanges } from '../chatMessages'
import { messageTurns, visibleTurns, type VariantKind } from '../chatBranches'
import { MessageActions } from './MessageActions'
import { preferredStatBlockDensity } from '../responsePreferences'
import { exportChat } from '../exportChat'
import { toSpellCardProps, toStatBlockCardProps } from '../gm/adapters'
import { GmThread, type GmThreadProps } from '../gm/GmThread'
import { ToolComposer, type ToolInvocation } from '../gm/ToolComposer'
import { ThreadImageAttachment } from '../gm/ThreadImageAttachment'
import { useConversationDrafts, type DraftStore } from '../gm/drafts'
import type { ArmedSuggestion, LaneActionId } from '../gm/laneState'
import { composerGate, requestFromEntry, turnsWithPendingWork } from '../gm/pendingWork'
import { usePins } from '../gm/pins'
import { toolAvailability, toolById } from '../gm/registry'
import { armDraft, parseDraft } from '../gm/slash'
import { loadToolAvailability } from '../gm/toolInvocationApi'
import { useToolInvocations, type ToolInvocations } from '../gm/useToolInvocations'
import {
  attachmentTurn,
  collapseSessionSpans,
  exchangesForExport,
  readTimelineForExport,
  turnFromExchange,
  turnsFromTimeline,
  useGmTimeline,
} from '../gm/gmTimeline'
import type { GmTurn, LoadTimelinePageFn } from '../gm/gmTimeline'
import { useAppNav } from './AppNav'
import { useShellLayout } from './breakpoints'
import type { ChatMode } from '../api'
import { useConversationStore } from './ConversationStoreContext'
import { conversationInChannel, useConversationIndex } from './conversationIndex'
import { useModelCatalogState } from './ModelCatalogContext'
import { preferenceToSend } from './modelPreference'
import { parseDiceNotation } from './diceNotation'
import { EMPTY_LABELS } from './modes'
import {
  getAttachments as defaultGetAttachments,
  getTimelinePage,
  postChat,
  uploadAttachment as defaultUploadAttachment,
} from '../api'
import { useCampaign } from './campaignContext'
import { CurrentUserContext } from './currentUser'
import { useCanvasActions } from './canvasContext'
import { useCampaignThreads } from './campaignThreads'
import { useDocumentEditComposer } from './useDocumentEditComposer'
import type {
  Attachment,
  AttachmentsResult,
  UploadAttachmentResult,
} from '../api'
import type { LoadHistoryFn, PostFn, SendOptions } from '../useChat'
import './ChatPane.css'

// ── Autoscroll (pp6q.1.3) ────────────────────────────────────────────────────
// Follow the newest message ONLY while the reader is already at the bottom.
// Scrolling on every render is the classic failure of this feature: it yanks
// the view out from under someone reading earlier history.
//
// 32px rather than an exact equality check — fractional scroll offsets are
// routine under browser zoom and HiDPI, so `scrollTop === scrollHeight -
// clientHeight` would classify a reader who never moved as "scrolled away"
// and silently stop following.
const AT_BOTTOM_THRESHOLD_PX = 32

function distanceFromBottom(el: HTMLElement): number {
  return el.scrollHeight - el.clientHeight - el.scrollTop
}

function historyOffset(feed: HTMLElement, turn: HTMLElement | null): number {
  // A page made entirely of opaque placeholders may have no stable turn.
  return turn ? feed.scrollTop + turn.getBoundingClientRect().top - feed.getBoundingClientRect().top : feed.scrollHeight
}

// ── File attachments (swe1.6) ────────────────────────────────────────────────

export type UploadAttachmentFn = (conversationId: string, file: File) => Promise<UploadAttachmentResult>
export type GetAttachmentsFn = (conversationId: string) => Promise<AttachmentsResult>

// ── Single-live-region announcer (agent-forge-harness-4oz) ──────────────────
// The exact phrase announced the moment a turn is SENT — asserted verbatim in
// ChatPane.test.tsx and ChatPane.stories.tsx > AwaitingAnswer, so it lives in
// one named place rather than as a string literal repeated at each call site.
const PENDING_ANNOUNCEMENT = 'Consulting the tomes…'

// agent-forge-harness-8tt: crossing the composer's CHAT_TEXT_MAX_CHARS bound
// (agent-forge-harness-764) — typically a paste, since typing one character
// at a time past 764 is rare — is announced through the SAME single live
// region, once each way. Deliberately generic (no character count): the
// count is already visible text and the field's accessible description
// (`chatPromptCounterMessage`, below the textarea) the instant it applies;
// this only announces the crossing itself. See ADR gm-workbench-interactions
// A-30 for the decision and docs/adr note below the announcer node.
const OVER_LIMIT_ANNOUNCEMENT = 'Message is over the character limit.'
const UNDER_LIMIT_ANNOUNCEMENT = 'Message is back under the character limit.'

// agent-forge-harness-764: the composer's own bound, mirroring the server's
// CHAT_TEXT_MAX_CHARS gate in service/app.py::chat() (same constant, same
// ceiling, checked before any provider work happens). Counted in code points
// like ToolComposer's BRIEF_MAX_CHARS counter (`briefCounterMessage`) — not
// `.length`, which counts UTF-16 units and would undercount astral characters
// (see ui/src/gm/documentFields.ts and DocumentField.test.tsx).
function chatPromptCounterMessage(length: number): string {
  return `${length} of ${CHAT_TEXT_MAX_CHARS} characters — shorten your message to send it.`
}

// ── Campaign GM threads (agent-forge-harness-1kg.2.5, PR-2) ──────────────────
// In the GM channel with a campaign in any state, a turn is the campaign's
// (brief section 7.7, critic 5). A campaign that is not usable yet sends
// nothing -- no /chat, no thread -- and says what to do next; the prompt stays
// on screen as the failed exchange (STATE-1), announced by the pane's one
// announcer like any failed turn. Copy constants `cub` may replace.
const CAMPAIGN_NOT_READY = {
  restoring: 'The campaign is still loading. Nothing was sent — try again in a moment.',
  failed: "Couldn't load the campaign. Nothing was sent — use Retry, or Continue without a campaign.",
  unavailable: "That campaign isn't available. Nothing was sent — choose Continue without a campaign to use GM chat.",
} as const
const THREAD_NOT_STARTED = "Couldn't start a GM thread. Nothing was sent — try again."

/** `useChat`'s own default turn, for the campaign wrapper to post through. */
const postTurn: PostFn = (prompt, mode, conversationId, modelPreference) =>
  postChat(prompt, mode, conversationId, undefined, modelPreference)

// ── Component ─────────────────────────────────────────────────────────────────

/** 1kg.3.4: the GM channel's history is the typed timeline, not `/messages`. */
const SKIP_RECALL: LoadHistoryFn = async () => ({ kind: 'ok', messages: [] })

export interface ChatPaneProps {
  post?: PostFn
  loadHistory?: LoadHistoryFn
  /** The GM channel's history (1kg.3.4). */
  loadTimeline?: LoadTimelinePageFn
  uploadAttachment?: UploadAttachmentFn
  getAttachments?: GetAttachmentsFn
  onComposerDialogChange?: (open: boolean) => void
  onChatInFlightChange?: (inFlight: boolean) => void
}

/** Which side of the GM boundary a pane is on: the GM channel reads the typed
 * timeline, every other channel reads `/messages`. */
type Side = 'gm' | 'chat'

export function ChatPane(props: ChatPaneProps): React.JSX.Element {
  const identity = React.useContext(CurrentUserContext)
  const account = identity?.user.id
  const canPreviewContext = identity?.authStatus === 'authenticated' && identity.user.role === 'dm'
  return <ChatPaneScoped key={account ?? 'guest'} {...props} account={account} canPreviewContext={canPreviewContext} />
}

function ChatPaneScoped({ account, onChatInFlightChange, ...props }: ChatPaneProps & {
  account: string | undefined
  canPreviewContext: boolean
}): React.JSX.Element {
  // 1kg.3.4: the GM channel and the others read history from different
  // sources, so crossing between them remounts the pane. Turns one source
  // already holds are then never drawn again beside the other's copy of them,
  // and a GM draft is never carried into another channel (RAIL-25).
  //
  // Never under a turn in flight, though: a remount would drop it — its answer
  // would never land, and the composer would unlock beside it. The pane holds
  // the side the turn was sent from until it settles, so the answer lands
  // there and is never drawn in the other side's lanes; then it crosses, and
  // the new side reads a history that now holds the turn.
  const { mode, conversationId } = useAppNav()
  const activeConversation = React.useRef({ mode, conversationId })
  React.useLayoutEffect(() => {
    activeConversation.current = { mode, conversationId }
  }, [mode, conversationId])
  const [held, setHeld] = React.useState<ChatMode | null>(null)
  const paneMode = held !== null && (held === 'gm') !== (mode === 'gm') ? held : mode
  const side: Side = paneMode === 'gm' ? 'gm' : 'chat'
  const holdWhilePending = React.useCallback((pending: boolean) => {
    setHeld(pending ? paneMode : null)
    onChatInFlightChange?.(pending)
  }, [paneMode, onChatInFlightChange])
  // 1kg.2.5 PR-2 (review pr212 H-2): on the GM side with a campaign in any
  // state, the pane belongs to that campaign's scope alone. A switch, a clear
  // or a pick remounts it, so nothing of the scope it left -- a failed first
  // turn, or one still in flight -- is drawn under the next (brief section 14,
  // I-13). Read off the held side, so leaving GM still never drops a turn.
  // Review pr212 M-1: `unavailable` names no campaign (SEC-3) and is no switch
  // of its own -- a restore refused, or a thread create refused mid-send -- so
  // the pane stays the one it was drawn over: a refused turn keeps its prompt
  // and its announced failure until the next pick or a clear.
  const { selection, scope } = useCampaign()
  const draftKey = mode === 'gm'
    ? conversationId ?? (scope === null ? null : `new:${scope.key}`)
    : `${mode}:${conversationId ?? ''}`
  const drafts = useConversationDrafts(draftKey)
  const tools = useToolInvocations(selection.kind === 'selected' ? selection.campaign.campaign_id : null)
  const pins = usePins(account)
  const owner = selection.kind === 'none' || selection.kind === 'unavailable'
    ? null
    : scope?.key ?? ('campaignId' in selection ? selection.campaignId : selection.kind)
  const [kept, setKept] = React.useState(owner)
  if (owner !== null && owner !== kept) setKept(owner)
  const campaign = side !== 'gm' || selection.kind === 'none' ? null : owner ?? kept ?? selection.kind
  return (
    <ChatPaneBody
      key={campaign === null ? side : `${side}:${campaign}`}
      {...props}
      account={account}
      side={side}
      mode={paneMode}
      onPendingChange={holdWhilePending}
      drafts={drafts}
      tools={tools}
      pins={pins}
      activeConversation={activeConversation}
    />
  )
}

interface ChatPaneBodyProps extends ChatPaneProps {
  account?: string
  canPreviewContext: boolean
  /** The mode's side of the GM boundary, or the side a turn in flight was sent from. */
  side: Side
  mode: ChatMode
  onPendingChange: (pending: boolean) => void
  drafts: DraftStore
  tools: ToolInvocations
  pins: ReturnType<typeof usePins>
  activeConversation: React.RefObject<{ mode: string; conversationId: string | null }>
}

function ChatPaneBody({
  account,
  canPreviewContext,
  side,
  mode,
  onPendingChange,
  post,
  loadHistory,
  loadTimeline,
  drafts,
  tools,
  pins,
  activeConversation,
  onComposerDialogChange,
  uploadAttachment = defaultUploadAttachment,
  getAttachments = defaultGetAttachments,
}: ChatPaneBodyProps): React.JSX.Element {
  const { mode: destination, conversationId: selectedId, setConversationId, openTavern } = useAppNav()
  const layout = useShellLayout()
  const gm = side === 'gm'
  const conversationStore = useConversationStore()
  const index = useConversationIndex()
  // The campaign provider already hides its ids outside their own GM scope.
  // Apply the same boundary to known legacy rows before recall or send.
  const conversationId = conversationInChannel(selectedId, mode, conversationStore, index.rows)
  const selectionAtSend = React.useMemo(() => ({ destination, selectedId, conversationStore }), [destination, selectedId, conversationStore])
  const currentSelection = React.useRef<typeof selectionAtSend | null>(null)
  React.useLayoutEffect(() => {
    currentSelection.current = selectionAtSend
    return () => { currentSelection.current = null }
  }, [selectionAtSend])
  // agent-forge-harness-bta: the preference this conversation's next turn
  // sends, by the one rule ModelPicker shows it by (`preferenceToSend`, read
  // against the same shared catalog): a started conversation's bound
  // preference ('auto' for one first sent before bta, whatever it stored),
  // else a stored id only if the SERVED catalog lists it. Never a raw stored
  // value — a pre-D-9 alias would be a 422 on every turn. Re-read on every
  // render (useConversationStore subscribes), so a pick made after mount lands.
  const [catalog] = useModelCatalogState()
  const conversation = conversationId !== null ? conversationStore.get(conversationId) : undefined
  const modelPreference = preferenceToSend(conversation, catalog)
  // agent-forge-harness-ekf / agent-forge-harness-4oz: the ONE announcer for
  // the whole pane — 4oz folded the pending announcement into this same node
  // (see its comment below) rather than leaving a second, per-exchange
  // `role="status"` span inside the transcript. Set to PENDING_ANNOUNCEMENT
  // when a turn is sent (handleSend, below) and to the settle outcome via
  // useChat's onTurnSettled seam — never from a recall, a conversation
  // switch or a re-render.
  const [arrival, setArrival] = React.useState('')
  const announceSlash = React.useCallback((next: string, previous: string) => {
    setArrival((spoken) => next !== '' || spoken === previous ? next : spoken)
  }, [])
  const handleTurnSettled = React.useCallback(
    (outcome: 'done' | 'error', _sentFor: string | null, shown: boolean) => {
      // agent-forge-harness-swg (pr114 M-1, pr129 M-1): this component is
      // never remounted on a conversation switch (see the comment on the
      // transcript region below), so a turn can settle after the user left
      // its conversation — or left and came back, by which time a recall has
      // replaced the pending reply. Announce an outcome only
      // when useChat reports the settle as SHOWN: applied to the messages on
      // screen and drawn there. Comparing conversation ids is not enough.
      if (shown) {
        setArrival(outcome === 'done' ? 'Answer received' : 'Answer failed')
        return
      }
      // pr129 M-2: a suppressed settle must not leave its turn's pending
      // phrase standing — the next send would set the SAME text, the live
      // region would not change, and that send's pending state would go
      // unannounced. Clearing to empty is itself silent (a removal from a
      // live region is not announced). Any other text is left alone.
      setArrival((current) => (current === PENDING_ANNOUNCEMENT ? '' : current))
    },
    [],
  )
  // A campaign thread is created on its first send, with no title, and reused
  // by the next send until a turn in it is opened (I-12); the id the turn went
  // to is the one useChat adopts. A campaign thread's prompt never reaches the
  // local store (RAIL-26: `handleSend` below).
  const { selection, scope, isCurrentScope, enabled } = useCampaign()
  const { ensureThread, onCueAttachment } = useCampaignThreads()
  const campaignPost = React.useMemo<PostFn | undefined>(() => {
    if (mode !== 'gm' || selection.kind === 'none') return undefined
    const base = post ?? postTurn
    const state = selection.kind
    const key = scope?.key ?? null
    return async (prompt, turnMode, id, preference) => {
      if (state !== 'selected') return { kind: 'error', message: CAMPAIGN_NOT_READY[state] }
      const thread = id ?? (await ensureThread())
      if (thread === null) return { kind: 'error', message: THREAD_NOT_STARTED }
      const result = await base(prompt, turnMode, thread, preference)
      if (result.kind !== 'ok') return result
      // Review pr212 H-2: an answer that lands after its scope was left names
      // no conversation, so useChat never adopts the old campaign's thread
      // into the stored id; the remount above has already dropped the turn.
      const current = key !== null && isCurrentScope(key)
      return { ...result, response: { ...result.response, conversation_id: current ? thread : null } }
    }
  }, [mode, selection.kind, scope, isCurrentScope, post, ensureThread])
  const postInChannel = React.useCallback<PostFn>(async (prompt, turnMode, id, preference) => {
    const result = await (campaignPost ?? post ?? postTurn)(prompt, turnMode, id, preference)
    if (result.kind !== 'ok') return result
    const returnedId = result.response.conversation_id
    const freshId = id === null && typeof returnedId === 'string' && returnedId !== '' ? returnedId : null
    if (campaignPost === undefined && index.isCurrent()) {
      if (freshId !== null) conversationStore.adopt(freshId, turnMode, prompt, preference)
      const legacyId = id ?? freshId
      if (legacyId !== null) index.bindAfterTurn(legacyId, turnMode)
    }
    // Save an answer to the channel that sent it, but never navigate back to
    // that channel on a late response after another selection or sign-out.
    if (freshId !== null && (currentSelection.current !== selectionAtSend || !index.isCurrent())) {
      return { ...result, response: { ...result.response, conversation_id: null } }
    }
    return result
  }, [campaignPost, post, index, conversationStore, selectionAtSend])
  const { messages, branches, chooseVariant, send, pending, inFlight, historyError, loadingHistory } = useChat({
    post: postInChannel,
    loadHistory: gm ? SKIP_RECALL : loadHistory,
    mode,
    conversationId,
    modelPreference,
    onConversationAdopted: setConversationId,
    // j9w: the server healed this conversation off a retired manual pick —
    // move the store onto the healed preference so the NEXT turn stops
    // sending the retired id and ModelPicker shows it. Wrapped (not passed
    // bare) so `rebindPreference` keeps its `this` — it is an ordinary
    // method, not a bound field like the store's own getSnapshot/subscribe.
    onPreferenceRebound: React.useCallback(
      (id: string, preference: string) => conversationStore.rebindPreference(id, preference),
      [conversationStore],
    ),
    onTurnSettled: handleTurnSettled,
  })
  // Keeps ChatPane on this side of the GM boundary while a turn is in flight.
  React.useEffect(() => {
    onPendingChange(inFlight)
  }, [onPendingChange, inFlight])
  // 1kg.3.4: in the GM channel a stored entry and a live turn become the same
  // GmTurn, so a reload draws an answer exactly as it arrived. The thread's
  // empty, loading and error states are §12.2's, which are today's.
  // 1kg.3.5 (I-10): a quiet session's start and end collapse over the WHOLE
  // drawn list, so the pair still collapses once Load earlier prepends one
  // half above the other.
  const timeline = useGmTimeline(conversationId, gm, loadTimeline)
  const [focusRequest, bumpFocusRequest] = React.useReducer((count: number) => count + 1, 0)
  const { runs: documentEdits, editTarget, editIssue, editAgain, retryEdit, clear: clearEditTarget, onEditStatus } = useDocumentEditComposer({
    active: gm && destination === 'gm' && selection.kind === 'selected', conversationId, drafts,
    focus: bumpFocusRequest, notice: setArrival,
  })
  const { addAttachment } = timeline
  React.useEffect(() => {
    if (!gm || conversationId === null) return
    return onCueAttachment((thread, entry) => {
      if (thread === conversationId) addAttachment(entry)
    })
  }, [gm, conversationId, onCueAttachment, addAttachment])
  const allGmTurns = React.useMemo(() => {
    if (!gm) return []
    const savedEdits = new Set<string>()
    const stored = turnsFromTimeline(timeline.items).map((turn) => {
      if (turn.kind !== 'edit') return turn
      const id = turn.invocation.invocation_id
      savedEdits.add(id)
      const local = documentEdits.get(id)
      const stored = turn.invocation
      return local !== undefined && (local.invocation.attempt > stored.attempt ||
        (local.invocation.attempt === stored.attempt && stored.status === 'working'))
        ? { ...turn, invocation: local.invocation, transport: local.transport } : turn
    })
    const liveEdits = [...documentEdits.values()]
      .filter(({ conversationId: thread, invocation }) => thread === conversationId && !savedEdits.has(invocation.invocation_id))
      .map(({ invocation, instruction, link, transport, scope: editScope }) => ({
        turn: {
          kind: 'edit' as const, key: `live:${invocation.invocation_id}`, document: link,
          instruction, invocation, transport, scope: editScope,
        },
        submittedAt: Date.parse(invocation.created_at),
      }))
    const { turns, liveTools } = conversationId === null
      ? { turns: stored, liveTools: [] }
      : turnsWithPendingWork(stored, tools.work, conversationId)
    const live = [
      ...toExchanges(messages).map((exchange) => ({ turn: turnFromExchange(exchange), submittedAt: exchange.submittedAt ?? 0 })),
      ...liveTools,
      ...liveEdits,
      ...timeline.recentAttachments.map(({ entry, receivedAt }) => ({ turn: attachmentTurn(entry), submittedAt: receivedAt })),
    ].sort((a, b) => a.submittedAt - b.submittedAt)
    return collapseSessionSpans([...turns, ...live.map(({ turn }) => turn)])
  }, [gm, timeline.items, timeline.recentAttachments, messages, conversationId, tools.work, documentEdits])
  const chat = React.useMemo(() => messageTurns(messages), [messages])
  const { visible, gmTurns } = React.useMemo(() => {
    const saved = new Map(allGmTurns.filter(t => t.kind === 'chat').map(t => [t.key, t]))
    const visible = visibleTurns([...(gm ? saved : chat).keys()], branches)
    const gmTurns: GmTurn[] = []
    for (const turn of allGmTurns) {
      if (turn.kind !== 'chat') {
        gmTurns.push(turn)
        continue
      }
      const choice = visible.get(turn.key)
      const selected = choice && saved.get(choice.key)
      if (selected) gmTurns.push({ ...selected, key: turn.key })
    }
    return { visible, gmTurns }
  }, [allGmTurns, branches, chat, gm])
  const lastChoice = branches.choices.size ? [...visible.values()].at(-1)?.key : undefined
  const threadError = gm ? timeline.error : historyError
  const threadLoading = gm ? timeline.loading : loadingHistory
  const threadLength = gm ? gmTurns.length : visible.size
  // 1kg.3.8 L3: a first window of nothing but empty pages can still leave a
  // cursor behind it, and the thread (with its Load earlier control) is then
  // what to draw, not the empty label.
  const threadEmpty = threadLength === 0 && !(gm && timeline.hasEarlier)
  const { draft, setDraft } = drafts
  // agent-forge-harness-764: block a submit before it ever reaches the wire,
  // mirroring the server-side gate in service/app.py::chat().
  const draftLength = codePointLength(draft)
  const overLength = draftLength > CHAT_TEXT_MAX_CHARS
  const counterId = React.useId()
  // 1kg.3.5 (RAIL-16, I-14 as the critic amended it): in the GM channel — the
  // pane on the GM side AND the mode `gm`, so neither held state of a turn
  // crossing the boundary counts — the field is never disabled: the GM can
  // keep typing while a turn is in flight. Send (and Enter) wait while this
  // pane has a plain turn in flight in ANY conversation (`inFlight`), not only
  // the visible one: `useChat` allows one request per mounted hook, and a Send
  // it silently refuses would clear the GM's text.
  const gmLive = gm && destination === 'gm'
  const showTools = gmLive && enabled
  const parsedDraft = showTools ? parseDraft(draft) : null
  const overPlainLength = editTarget === undefined &&
    (parsedDraft === null || parsedDraft.kind === 'plain' || parsedDraft.kind === 'escaped')
    && overLength
  const sendBlocked = inFlight || pending
  // agent-forge-harness-8tt: announce the crossing itself — once when the
  // draft first goes over CHAT_TEXT_MAX_CHARS and once when it comes back
  // under — through the SAME `.chat-pane__arrival` node, never a second live
  // region. Keyed on the overLength→!overLength (and back) TRANSITION via
  // this ref, not on overLength's value directly. Outside the GM channel the
  // field is disabled while `pending`, so there it cannot change mid-turn. In
  // the GM channel it stays live (1kg.3.5): a crossing made mid-turn replaces
  // the pending phrase on this same node, and the turn's settle then
  // announces its outcome as usual (a suppressed settle clears only the
  // pending phrase, pr129 M-2, so it leaves this one alone). Further edits
  // that leave the draft over the bound — a paste growing an already-over-
  // length draft, or one more keystroke — must NOT re-announce (the visible counter already
  // updates every keystroke; the live region does not need to). Returning to a
  // different draft can also cross the limit.
  const wasOverLengthRef = React.useRef(overPlainLength)
  React.useEffect(() => {
    if (overPlainLength !== wasOverLengthRef.current) {
      setArrival(overPlainLength ? OVER_LIMIT_ANNOUNCEMENT : UNDER_LIMIT_ANNOUNCEMENT)
      wasOverLengthRef.current = overPlainLength
    }
  }, [overPlainLength])
  // Give each visit a fresh key. A return to a thread waits for its current
  // attachment read before the preview can show any previously loaded names.
  const attachmentVisit = React.useMemo(() => ({ conversationId, getAttachments }), [conversationId, getAttachments])
  const currentAttachmentVisit = React.useRef<typeof attachmentVisit | null>(null)
  React.useLayoutEffect(() => {
    currentAttachmentVisit.current = attachmentVisit
    return () => { currentAttachmentVisit.current = null }
  }, [attachmentVisit])
  const [attachmentState, setAttachmentState] = React.useState<{
    visit: typeof attachmentVisit
    status: 'loading' | 'ready' | 'unavailable'
    attachments: Attachment[]
  } | null>(null)
  const currentAttachments = attachmentState?.visit === attachmentVisit ? attachmentState : null
  const attachments = currentAttachments?.attachments ?? []
  const [attachmentError, setAttachmentError] = React.useState<{
    visit: typeof attachmentVisit
    message: string
  } | null>(null)
  const fileInputRef = React.useRef<HTMLInputElement>(null)
  const campaignId = selection.kind === 'selected' ? selection.campaign.campaign_id : null
  const [exportStatus, setExportStatus] = React.useState<{
    selection: typeof selectionAtSend; pending: boolean; message: string
  } | null>(null)
  const activeExport = React.useRef<typeof selectionAtSend | null>(null)
  const shownExport = exportStatus?.selection === selectionAtSend ? exportStatus : null

  async function exportConversation(): Promise<void> {
    const exchanges = toExchanges(messages)
    if (!gmLive || campaignId === null || conversationId === null || scope === null) {
      exportChat(gm ? [...exchangesForExport(timeline.items), ...exchanges] : exchanges)
      return
    }
    if (activeExport.current === selectionAtSend) return
    activeExport.current = selectionAtSend
    const current = () => currentSelection.current === selectionAtSend && isCurrentScope(scope.key)
    const preparing = 'Preparing export…'
    const unavailable = 'Could not export the full conversation. Try again.'
    const signal = AbortSignal.timeout(30_000)
    setExportStatus({ selection: selectionAtSend, pending: true, message: preparing })
    setArrival(preparing)
    try {
      const read = await readTimelineForExport(conversationId, (id, cursor) => {
        if (!current() || signal.aborted) return Promise.resolve({ kind: 'error', message: unavailable })
        return loadTimeline ? loadTimeline(id, cursor)
          : getTimelinePage(id, cursor, (resource, init) => fetch(resource, { ...init, cache: 'no-store', signal }))
      })
      if (!current()) return
      if (read.kind !== 'ok') throw new Error(unavailable)
      exportChat([...exchangesForExport(read.items), ...exchanges.filter((turn) => turn.status !== 'done')], {
        campaignId, conversationId, origin: window.location.origin, items: read.items,
      })
      setExportStatus(null)
      setArrival('Download started.')
    } catch {
      if (current()) {
        setExportStatus({ selection: selectionAtSend, pending: false, message: unavailable })
        setArrival(unavailable)
      }
    } finally {
      if (activeExport.current === selectionAtSend) activeExport.current = null
    }
  }

  const [availabilityAttempt, setAvailabilityAttempt] = React.useState(0)
  const [capabilities, setCapabilities] = React.useState<{
    key: string
    tools: Awaited<ReturnType<typeof loadToolAvailability>>
  } | null>(null)
  const availabilityKey = gmLive && campaignId !== null ? `${campaignId}:${availabilityAttempt}` : null
  const checked = capabilities !== null && capabilities.key === availabilityKey
  const availability = React.useMemo(() => {
    const available = (checked && capabilities.tools) || toolAvailability(null)
    if (!showTools || !campaignId) return available
    const tools = { ...available }
    for (const id of ['portrait', 'map'] as const) {
      if (!tools[id].enabled) tools[id] = {
        enabled: false, reason: `${tools[id].reason ?? 'Image generation is unavailable.'} Use Attach image for an existing image.`,
      }
    }
    return tools
  }, [checked, capabilities, showTools, campaignId])
  React.useEffect(() => {
    if (availabilityKey === null || campaignId === null) return
    let left = false
    void loadToolAvailability(campaignId).then((available) => {
      if (!left) setCapabilities({ key: availabilityKey, tools: available })
    })
    return () => { left = true }
  }, [availabilityKey, campaignId])

  const { submit: submitTool, adopt: adoptTool, action: handleToolAction } = tools
  const storedTools = React.useMemo(() => {
    const entries = timeline.items.flatMap((item) =>
      item.kind === 'ok' && item.value.entry_kind === 'tool'
        ? [[item.value.invocation.invocation_id, item.value] as const]
        : [])
    return new Map(entries)
  }, [timeline.items])
  React.useEffect(() => {
    if (!gmLive || campaignId === null || conversationId === null) return
    for (const entry of storedTools.values()) {
      if (entry.invocation.status !== 'working') continue
      adoptTool(requestFromEntry(entry, { conversationCampaignId: campaignId, conversationId }), entry.invocation)
    }
  }, [adoptTool, campaignId, conversationId, gmLive, storedTools])

  const armSuggestion = ({ toolId, brief, sourceEntryId }: ArmedSuggestion) => {
    const tool = toolById(toolId)
    if (!gmLive || !tool || !availability[toolId]?.enabled) return
    clearEditTarget()
    drafts.setDraft(
      brief === null ? armDraft(drafts.draft, tool) : `${tool.command} ${brief}`,
      sourceEntryId === null ? null : { toolId, entryId: sourceEntryId },
    )
    bumpFocusRequest()
  }
  const toolLaneProps: GmThreadProps['toolLaneProps'] = (turn) => {
    if (!gmLive || campaignId === null || conversationId === null) return {}
    const id = turn.invocation.invocation_id
    const entry = storedTools.get(id)
    const request = tools.work.entries.get(id)?.request
      ?? (entry ? requestFromEntry(entry, { conversationCampaignId: campaignId, conversationId }) : null)
    if (!request || request.campaign_id !== campaignId) return {}
    const act = (laneAction: LaneActionId) => {
      const result = handleToolAction(request, entry?.invocation ?? turn.invocation, laneAction)
      if (result?.type !== 'arm') return
      const tool = toolById(result.toolId)
      if (!tool) return
      clearEditTarget()
      drafts.setDraft(`${tool.command} ${result.brief}`, null)
      bumpFocusRequest()
    }
    return {
      availability,
      campaignId,
      conversationId,
      bestiary: { conversationId, onSaved: bumpDocumentsVersion },
      onArmSuggestion: armSuggestion,
      onRetry: () => act('try-again'),
      onCancel: () => act('cancel'),
      onCheckAgain: () => act('check-again'),
      onEditBrief: () => act('edit-brief'),
      onRunAgain: () => act('run-again'),
    }
  }
  const handleToolSubmit = async ({ tool, brief }: ToolInvocation) => {
    if (!gmLive || campaignId === null || scope === null) return
    const thread = conversationId ?? await ensureThread()
    if (!isCurrentScope(scope.key)) return
    if (thread === null) {
      drafts.restoreDraft(drafts.draft)
      setArrival(THREAD_NOT_STARTED)
      return
    }
    const current = activeConversation.current
    if (conversationId === null && current.mode === 'gm' && current.conversationId === null) setConversationId(thread)
    const sourceId = drafts.source?.toolId === tool.id ? drafts.source.entryId : null
    const result = await submitTool({
      schema_version: CONTRACT_VERSION,
      invocation_id: crypto.randomUUID(),
      tool_id: tool.id,
      campaign_id: campaignId,
      conversation_id: thread,
      brief,
      ...(sourceId === null ? {} : { source_entry_id: sourceId }),
    })
    if (result?.kind === 'refused' && result.error.code === 'cap_reached') drafts.restoreDraft(drafts.draft, thread)
  }
  const gate = composerGate(tools.work, { chatInFlight: sendBlocked, now: tools.now })
  const chatBlocked = sendBlocked || (showTools && gate.workbenchBusy)

  // Autoscroll (pp6q.1.3). A fresh thread starts at the bottom by definition.
  const feedRef = React.useRef<HTMLDivElement>(null)
  const imageTrigger = React.useRef<HTMLButtonElement>(null)
  // 1kg.6.3: the Workbench canvas. `Open in canvas` on a tool result is an explicit
  // gesture (CANVAS-3); nothing else in this pane ever opens or closes a document
  // (CANVAS-4/18). The composer and the Conversation region are handed over as refs,
  // so the canvas can return focus to the composer and the shell can skip to the
  // conversation without querying the DOM. These are the stable canvas ACTIONS, so a
  // document loading, opening or closing never re-renders this pane (C-13).
  const { openDocument, composerRef, setChatRegion, bumpDocumentsVersion, acceptDocument } = useCanvasActions()
  const mediaScope = React.useMemo(() => gmLive && account && conversationId && campaignId
    ? { actorId: account, conversationId, onSaved: bumpDocumentsVersion, acceptDocument } : undefined,
  [gmLive, account, conversationId, campaignId, bumpDocumentsVersion, acceptDocument])
  const openFromLink = React.useCallback(
    (link: DocumentLink): void => {
      void openDocument({ documentId: link.document_id, title: link.title }, { gesture: true })
    },
    [openDocument],
  )
  const setFeed = React.useCallback(
    (element: HTMLDivElement | null): void => {
      feedRef.current = element
      setChatRegion(element)
    },
    [setChatRegion],
  )
  const [atBottom, setAtBottom] = React.useState(true)
  const followingLatest = React.useRef(true)
  const lastFollowTop = React.useRef<number | null>(null)

  // Measure the first existing turn before pagination starts. On a rotating
  // phone, the rest of the transcript can rewrap while Canvas is open.
  const earlierScrollAdjustRef = React.useRef<{
    conversationId: string | null
    turn: HTMLElement | null
    offset: number
    readerTop: number
    ready: boolean
  } | null>(null)
  // How many stored entries were drawn when Load earlier was pressed, so the
  // settle announcement can tell a walk that found turns from one that found
  // none (1kg.3.8 L4).
  const itemsAtPressRef = React.useRef(0)
  // The other half of STATE-7's pair (below): whether the settle-announcement
  // effect just saw a walk that was THIS conversation's, so switching away
  // mid-walk cannot fire a stale "loaded"/"failed" phrase once the NEW
  // conversation's own (unrelated) loadingEarlier happens to read false.
  const wasLoadingEarlierRef = React.useRef(false)
  React.useEffect(() => {
    wasLoadingEarlierRef.current = false
  }, [conversationId])

  const restoreAfterPrepend = React.useCallback((feed: HTMLDivElement) => {
    const before = earlierScrollAdjustRef.current
    // Canvas conceals the feed on phones. Its zero height cannot measure the
    // new page; keep the adjustment until the conversation is visible again.
    if (!before?.ready || feed.clientHeight === 0) return
    earlierScrollAdjustRef.current = null
    if (before.turn === null || feed.contains(before.turn)) {
      // Set the absolute target so a browser that already anchored the old
      // turn doesn't compensate for the same inserted page a second time.
      feed.scrollTop = before.readerTop + historyOffset(feed, before.turn) - before.offset
    }
  }, [])
  React.useLayoutEffect(() => {
    const before = earlierScrollAdjustRef.current
    if (!before) return
    if (before.conversationId !== conversationId || timeline.earlierError !== null) {
      earlierScrollAdjustRef.current = null
      return
    }
    if (timeline.loadingEarlier) return
    before.ready = true
    if (feedRef.current) restoreAfterPrepend(feedRef.current)
  }, [timeline.items, timeline.loadingEarlier, timeline.earlierError, conversationId, restoreAfterPrepend])

  const { loadEarlier } = timeline
  const itemCount = timeline.items.length
  const handleLoadEarlier = React.useCallback((turn: HTMLElement | null) => {
    const feed = feedRef.current
    if (feed) {
      earlierScrollAdjustRef.current = {
        conversationId, turn, offset: historyOffset(feed, turn), readerTop: feed.scrollTop, ready: false,
      }
    }
    itemsAtPressRef.current = itemCount
    // agent-forge-harness-ekf / agent-forge-harness-4oz: the same single
    // announcer, not a live region of GmThread's own (STATE-7 rations this
    // to one announcement now and one when the walk settles, below).
    setArrival('Loading earlier turns…')
    loadEarlier()
  }, [loadEarlier, conversationId, itemCount])

  // The other half of STATE-7's pair: once a Load earlier walk settles,
  // announce how it went. Keyed on the loadingEarlier→settled transition so
  // this never fires on mount or from an unrelated rerender.
  React.useEffect(() => {
    if (wasLoadingEarlierRef.current && !timeline.loadingEarlier) {
      setArrival(
        timeline.earlierError !== null
          ? 'Couldn’t load earlier turns'
          : itemCount > itemsAtPressRef.current
            ? 'Earlier turns loaded'
            : 'No earlier turns found',
      )
    }
    wasLoadingEarlierRef.current = timeline.loadingEarlier
  }, [timeline.loadingEarlier, timeline.earlierError, itemCount])

  const pinToLatest = React.useCallback((feed: HTMLDivElement) => {
    feed.scrollTop = feed.scrollHeight
    // The browser clamps the requested value and delivers the scroll event later.
    lastFollowTop.current = feed.scrollTop
  }, [])

  const scrollToLatest = React.useCallback(() => {
    const feed = feedRef.current
    if (!feed) return
    earlierScrollAdjustRef.current = null
    followingLatest.current = true
    pinToLatest(feed)
    setAtBottom(true)
  }, [pinToLatest])

  // Opening a thread starts at its newest turn. Switching between Chat and
  // Canvas leaves this choice alone because it keeps the same conversation.
  React.useLayoutEffect(scrollToLatest, [conversationId, scrollToLatest])

  const handleFeedScroll = React.useCallback(() => {
    const feed = feedRef.current
    if (!feed || feed.clientHeight === 0) return
    const earlier = earlierScrollAdjustRef.current
    if (earlier && !earlier.ready) earlier.readerTop = feed.scrollTop
    // An image may have grown since our last write. At the same offset the
    // reader hasn't moved; let the resize observer follow the new bottom.
    if (followingLatest.current && feed.scrollTop === lastFollowTop.current) return
    lastFollowTop.current = null
    followingLatest.current = distanceFromBottom(feed) <= AT_BOTTOM_THRESHOLD_PX
    setAtBottom(followingLatest.current)
  }, [])

  // A recalled thread can finish loading behind Canvas; its images can also gain
  // height after the turn arrives. Follow the newest message when layout settles
  // only if the reader has not scrolled back into the conversation.
  React.useEffect(() => {
    const feed = feedRef.current
    if (!feed || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => {
      restoreAfterPrepend(feed)
      if (followingLatest.current && feed.clientHeight > 0) pinToLatest(feed)
    })
    observer.observe(feed)
    if (feed.firstElementChild) observer.observe(feed.firstElementChild)
    return () => observer.disconnect()
  }, [pinToLatest, restoreAfterPrepend])

  // Follow new content only when the reader is already at the bottom. Keyed on
  // messages (new turn, or a pending turn resolving into a longer answer) and
  // on the scope, so opening a conversation lands at its newest message.
  React.useEffect(() => {
    if (!followingLatest.current) return
    const feed = feedRef.current
    if (!feed) return
    pinToLatest(feed)
  }, [messages, conversationId, timeline.items, tools.work, pinToLatest])

  const sendText = React.useCallback((trimmed: string, action?: SendOptions) => {
    // The same gate as Send's `disabled`, so Enter never clears a draft that
    // `send` would refuse (1kg.3.5, I-14).
    if (!trimmed || chatBlocked || codePointLength(trimmed) > CHAT_TEXT_MAX_CHARS) return
    if (conversationId !== null && campaignPost === undefined) {
      // bta: record what this first turn binds the conversation to — the same
      // value `send` posts below, both read from this render. Never for a
      // campaign's turn (RAIL-26): its prompt stays out of web storage.
      conversationStore.recordFirstPrompt(conversationId, trimmed, modelPreference)
    }
    // agent-forge-harness-ekf / agent-forge-harness-4oz: nothing else ever
    // changes the announcer — not a recall, not a conversation switch — only
    // sending the NEXT turn, which re-announces the pending phrase on this
    // SAME already-mounted node (never a fresh node mounted with its text
    // already inside it — that shape is the defect 4oz fixed).
    setArrival(PENDING_ANNOUNCEMENT)
    send(trimmed, action ?? (lastChoice ? { kind: 'continue', after: lastChoice } : undefined))
  }, [campaignPost, conversationId, conversationStore, modelPreference, chatBlocked, send, lastChoice])

  function actions(slot: string, kind: VariantKind, prompt: string | null, answer: string, sourceMode: ChatMode = mode) {
    const choice = visible.get(slot)
    if (!choice || (kind === 'prompt' && prompt === null)) return null
    const versions = choice[kind]
    const original = chat.get(choice.key)?.prompt
    // A cross-channel entry can be read and copied, never silently replayed in this channel.
    const canSubmit = sourceMode === mode && prompt !== null && (kind === 'prompt' ||
      (prompt.trim() !== '' && (prompt.length <= CHAT_TEXT_MAX_CHARS || codePointLength(prompt.trim()) <= CHAT_TEXT_MAX_CHARS)))
    return (
      <MessageActions
        kind={kind}
        messageKey={choice.key}
        text={kind === 'prompt' ? prompt ?? '' : answer}
        blocked={chatBlocked}
        onAnnounce={setArrival}
        onSubmit={canSubmit ? (text) => {
          if (prompt !== null) sendText(kind === 'prompt' ? text : prompt.trim(), { kind, slot, original })
        } : undefined}
        variants={{
          index: versions.index, count: versions.items.length,
          select(index) {
            if (chatBlocked) return
            chooseVariant(slot, kind, index)
            setArrival(`${kind === 'prompt' ? 'Prompt' : 'Answer'} ${index + 1} of ${versions.items.length}.`)
          },
        }}
      />
    )
  }
  const handleSend = React.useCallback(() => {
    if (sendBlocked || overLength || draft.trim() === '') return
    sendText(draft.trim())
    setDraft('')
  }, [draft, overLength, sendBlocked, sendText, setDraft])

  const handleKeyDown = React.useCallback(
    (e: React.KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        handleSend()
      }
    },
    [handleSend],
  )

  // Load a conversation's previously-attached files when it opens. Pure
  // derivation above already shows an empty row for a new/no scope; the
  // effect only does the async fetch, never a synchronous setState.
  React.useEffect(() => {
    if (conversationId === null) return
    let cancelled = false
    async function load(id: string) {
      // A rejecting GetAttachmentsFn degrades like an error result.
      const result = await getAttachments(id).catch(() => null)
      if (cancelled || currentAttachmentVisit.current !== attachmentVisit) return
      setAttachmentState((previous) => {
        const uploadedDuringRead = previous?.visit === attachmentVisit ? previous.attachments : []
        if (result?.kind !== 'ok') {
          return { visit: attachmentVisit, status: 'unavailable', attachments: uploadedDuringRead }
        }
        const listed = new Set(result.attachments.map(({ id: attachmentId }) => attachmentId))
        return {
          visit: attachmentVisit,
          status: 'ready',
          attachments: [...result.attachments, ...uploadedDuringRead.filter(({ id: attachmentId }) => !listed.has(attachmentId))],
        }
      })
    }
    void load(conversationId)
    return () => { cancelled = true }
  }, [attachmentVisit, conversationId, getAttachments])

  const handleFileSelected = React.useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0]
      e.target.value = '' // allow re-selecting the same file later
      if (!file || conversationId === null) return
      setAttachmentError(null)
      void uploadAttachment(conversationId, file).then(
        (result) => {
          const activeVisit = currentAttachmentVisit.current
          if (result.kind !== 'ok') {
            if (activeVisit === attachmentVisit) setAttachmentError({ visit: attachmentVisit, message: result.message })
            return
          }
          // The same owner may return while this upload is still in flight.
          // Acknowledged files belong to the thread, even on a later visit.
          if (activeVisit?.conversationId !== conversationId) return
          setAttachmentState((prev) => ({
            visit: activeVisit,
            status: prev?.visit === activeVisit ? prev.status : 'loading',
            attachments: prev?.visit === activeVisit
              ? [...prev.attachments.filter(({ id }) => id !== result.attachment.id), result.attachment]
              : [result.attachment],
          }))
        },
        // A rejecting UploadAttachmentFn surfaces like an error result instead
        // of vanishing into an unhandled rejection (useChat's posture).
        () => {
          if (currentAttachmentVisit.current === attachmentVisit) {
            setAttachmentError({ visit: attachmentVisit, message: "Couldn't upload the file — please try again." })
          }
        },
      )
    },
    [attachmentVisit, conversationId, uploadAttachment],
  )

  const attachmentControl = (
    <>
      <input
        ref={fileInputRef}
        type="file"
        accept=".txt,.md,.pdf"
        aria-label="Attach file"
        aria-hidden="true"
        tabIndex={-1}
        className="chat-pane__file-input"
        onChange={handleFileSelected}
      />
      <IconButton
        icon="attach_file"
        ariaLabel="Attach file"
        onClick={() => fileInputRef.current?.click()}
        disabled={conversationId === null}
      />
    </>
  )

  return (
    <div className="chat-pane">
      {/* Message list. The scroller carries the parchment ground (the DS ships
          .aether-parchment and its own ChatView mock applies it to the feed);
          the inner __column is the centered reading measure, so prose does not
          run the full width of a wide viewport. */}
      {/* agent-forge-harness-27h: the feed is the scroller, and until the
          shell got stories nothing in it was focusable — so a keyboard-only
          reader could not scroll back through their own conversation at all
          (axe `scrollable-region-focusable`, WCAG 2.1.1). It only escaped
          notice because an answer WITH citations happens to contain a
          focusable <summary>; a recalled history has none.

          `tabIndex={0}` puts the transcript in the tab order, where PageUp,
          PageDown and the arrow keys scroll it, and `role="region"` +
          `aria-label` give that new stop the name a focusable region needs, so
          assistive tech announces it as something rather than as a bare group.

          Rework 1 — this was briefly `role="log"`, and that was broader than
          the defect. `log` carries an implicit `aria-live="polite"` over
          EVERYTHING inside it, the user's own prompts included; and
          WorkspaceShell mounts ChatPane with no `key` while useChat replaces
          `messages` in place (its effect keys on `conversationId`), so
          switching conversations mutates the live region rather than
          remounting it — a recalled 40-turn history arriving as "new" content.
          Both the pending state AND the resolution of a turn are announced
          (agent-forge-harness-ekf / agent-forge-harness-4oz) by the single,
          persistent `role="status"` node BELOW this transcript
          (`.chat-pane__arrival`), never by this region itself and never by a
          second node inside it.

          Axe has no rule for any of this, in either direction, so
          ChatPane.stories.tsx > TranscriptIsANamedRegionNotALiveRegion pins
          the role by name. */}
      <div
        className="chat-pane__exchanges aether-parchment"
        data-following={atBottom || undefined}
        ref={setFeed}
        onScroll={handleFeedScroll}
        role="region"
        aria-label="Conversation"
        tabIndex={0}
      >
        <div className="chat-pane__column">
        {/* History recall failed — recoverable: the thread starts empty. */}
        {threadError && <ChatMessage role="system">{threadError}</ChatMessage>}

        {threadEmpty && threadLoading ? (
          // agent-forge-harness-swg (pr116 M-1): NOT a live region. This node
          // used to carry `role="status"` mounted together with its own
          // text — a SECOND live region alongside `.chat-pane__arrival`
          // below, which is exactly the shape agent-forge-harness-4oz exists
          // to rule out (see the comment on the transcript region above and
          // on `.chat-pane__arrival` below). A recall is visible, sighted
          // text; the pane's one live region stays silent for it, same as
          // for a conversation switch (E6 in ChatPane.test.tsx: "a recall
          // announces nothing"). Applies on both sides of the GM boundary —
          // `threadLoading` is `timeline.loading` on the GM side (1kg.3.4).
          <p className="chat-pane__empty">
            Recalling the conversation…
          </p>
        ) : threadEmpty ? (
          !threadError && <p className="chat-pane__empty">{EMPTY_LABELS[mode]}</p>
        ) : gm ? (
          <GmThread
            chatActions={(turn, kind) => actions(turn.key, kind, turn.prompt,
              turn.answer.state === 'answered' ? turn.answer.answer.text : '', turn.mode)}
            onEditStatus={onEditStatus}
            editAgain={editAgain}
            onRetryEdit={retryEdit}
            turns={gmTurns}
            campaignId={scope?.campaignId}
            mediaScope={mediaScope}
            hasEarlier={timeline.hasEarlier}
            loadingEarlier={timeline.loadingEarlier}
            earlierError={timeline.earlierError}
            onLoadEarlier={handleLoadEarlier}
            onOpenDocument={openFromLink}
            toolLaneProps={toolLaneProps}
          />
        ) : (
          [...visible].map(([slot, choice]) => {
            const turn = chat.get(choice.key)
            if (!turn) return null
            const { prompt, reply: message } = turn
            return (
              <React.Fragment key={slot}>
                <div className="chat-action-host">
                  <ChatMessage role="player">{prompt.content}</ChatMessage>
                  {actions(slot, 'prompt', prompt.content, '', prompt.mode)}
                </div>
                {message && <div className="chat-action-host">
                  {(message.status === 'pending' || message.status === 'streaming') && (
                    <ChatMessage role="dm">
                      {/* Purely decorative (aria-hidden) — the pending state is
                          announced once for the whole pane, by the single
                          `.chat-pane__arrival` live region below, not by a node
                          here. A second, per-exchange `role="status"` span used
                          to live in this spot; keeping it would be the
                          two-live-regions-in-one-pane defect
                          agent-forge-harness-4oz exists to fix (swapping the
                          announcement for a silent animation would, in turn, be
                          an a11y regression dressed as polish — pp6q.1.5 — which
                          is why the arrival node below carries it instead). */}
                      <span className="chat-pane__typing" aria-hidden="true">
                        <i className="chat-pane__dot" />
                        <i className="chat-pane__dot" />
                        <i className="chat-pane__dot" />
                      </span>
                    </ChatMessage>
                  )}

                  {message.status === 'done' && (
                    <>
                      <ChatMessage role="dm">
                        {/* Model output — rendered through DOMPurify, never raw
                            (pp6q.1.1). See components/Markdown.tsx. */}
                        <Markdown source={message.content} />
                      </ChatMessage>

                      {/* Structured content (z7fl.4) is additive, alongside the
                          prose. The
                          structuring call is a separate, schema-constrained LLM
                          extraction: its prompt guarantees it won't invent facts,
                          but nothing guarantees it captures every fact in the
                          answer. Hiding the prose risked silently dropping
                          content the fixed SpellContent/StatBlockContent schema
                          has no field for. */}
                      {message.metadata.spell_content && (
                        <SpellCard {...toSpellCardProps(message.metadata.spell_content)} density="default" />
                      )}
                      {message.metadata.stat_block && (
                        <StatBlockCard
                          {...toStatBlockCardProps(message.metadata.stat_block)}
                          density={preferredStatBlockDensity('default')}
                        />
                      )}

                      {/* Dice roll — parse answer for dice notation */}
                      {(() => {
                        const dice = parseDiceNotation(message.content)
                        if (!dice || !message.metadata.answerable) return null
                        return (
                          <div className="chat-pane__dice">
                            <DiceRoll
                              die={dice.die}
                              value={dice.value}
                              modifier={dice.modifier}
                            />
                          </div>
                        )
                      })()}

                      {/* Spell-usage suggestions — rendered apart from the answer */}
                      <SuggestionCards suggestions={message.metadata.suggestions} className="chat-pane__suggestions" />

                      {/* Sources */}
                      {message.metadata.answerable && message.metadata.sources.length > 0 && (
                        <Card variant="outlined" padded={false} className="chat-pane__sources">
                          <SourceList sources={message.metadata.sources} />
                        </Card>
                      )}
                    </>
                  )}

                  {message.status === 'error' && (
                    <ChatMessage role="system">{message.error}</ChatMessage>
                  )}
                  {actions(slot, 'answer', prompt.content, message.status === 'done' ? message.content : '', prompt.mode)}
                </div>}
              </React.Fragment>
            )
          })
        )}
        {branches.choices.size > 0 && (
          <p className="message-actions__notice">Switching versions only changes this view. Reopening the chat shows saved turns in order.</p>
        )}
        </div>
      </div>

      {/* agent-forge-harness-ekf / agent-forge-harness-4oz — the ONE
          announcer for the whole pane. A SIBLING of the transcript above,
          never inside `region "Conversation"`: the transcript stays a named,
          focusable region and NOT a live region (see the comment on it
          above). This node is mounted for the whole life of the pane — it is
          never conditionally rendered, because a live region that appears
          together with its text is the defect this bead exists to fix (a
          removal from a live region is not announced, and neither is text
          that was already there the instant a node first mounted).

          agent-forge-harness-4oz folded the pending announcement into this
          same node instead of leaving a second, per-exchange `role="status"`
          span inside the transcript (the shape `ekf` shipped it in) — two
          live regions in one pane is the less reliable shape for real screen
          readers, and this node was already mounted-empty-then-filled, so it
          is the one to consolidate onto.

          Its text now changes exactly twice per turn THIS pane sent: to
          PENDING_ANNOUNCEMENT the moment the turn is SENT (`handleSend`,
          above), and to the settle outcome the moment the turn SETTLES
          (`handleTurnSettled`, above) — or, for a settle that is never shown
          (the user left its conversation), silently back to empty instead
          (agent-forge-harness-swg, pr129 M-2). Apart from Load earlier and
          the composer's over-length crossing (both below), nothing else ever
          changes it — not a history recall, not a conversation switch. Shape
          copied from `gm/ToolComposer.tsx`'s own persistent `role="status"`
          node.

          1kg.3.6 (STATE-7) reuses this SAME node, the same way, for Load
          earlier: exactly twice per press, to a starting phrase in
          `handleLoadEarlier` and to the outcome once `useGmTimeline`'s
          `loadingEarlier` settles — never a second `role="status"` inside
          `GmThread` for it.

          agent-forge-harness-8tt reuses it a third way, for the composer's
          CHAT_TEXT_MAX_CHARS bound (agent-forge-harness-764): once when the
          draft crosses over it and once when it comes back under (the
          `wasOverLengthRef` effect above `overLength`, below) — never a
          second live region for it, and never re-announced while the draft
          stays over. ADR gm-workbench-interactions.md, A-30. */}
      <p role="status" className="chat-pane__sr-only chat-pane__arrival">
        {arrival}
      </p>

      <div className="chat-pane__utilities">
        {/* Jump-to-latest — only while the reader has scrolled away (pp6q.1.3).
            A real <button> rather than a floating decoration so it is keyboard
            reachable and announced, like the ChatGPT/Claude equivalent. */}
        {!atBottom && threadLength > 0 && (
          <div className="chat-pane__jump">
            <button
              type="button"
              className="chat-pane__jump-button"
              onClick={scrollToLatest}
            >
              <span className="material-symbols-rounded" aria-hidden="true">arrow_downward</span>
              Jump to latest
            </button>
          </div>
        )}

        {/* Attachments — files attached to this conversation (swe1.6) */}
        {attachments.length > 0 && (
          <div className="chat-pane__attachments">
            {attachments.map((a) => (
              <Chip key={a.id} type="assist" icon="description" label={a.filename} />
            ))}
          </div>
        )}
        {attachmentError?.visit === attachmentVisit && <ChatMessage role="system">{attachmentError.message}</ChatMessage>}
        {shownExport && <p className="chat-pane__export-feedback">{shownExport.message}</p>}

        <div className="chat-pane__controls">
          <div className="chat-pane__toolbar">
            {showTools && campaignId && scope && selectedId === conversationId && <ThreadImageAttachment
              key={conversationId ?? scope.key} campaignId={campaignId} triggerRef={imageTrigger} onOpenChange={onComposerDialogChange}
              getThread={() => conversationId ? Promise.resolve(conversationId) : ensureThread()}
              onAttached={(thread, entry) => {
                if (!isCurrentScope(scope.key) || currentSelection.current !== selectionAtSend) return
                if (conversationId === null) {
                  drafts.moveToThread(thread)
                  setConversationId(thread)
                }
                addAttachment(entry, thread)
                setArrival(entry.use === 'map' ? 'Map added to the GM thread.' : 'Portrait added to the GM thread.')
              }}
            />}
            <IconButton
              icon="download"
              ariaLabel="Export chat"
              aria-disabled={shownExport?.pending || undefined}
              onClick={() => void exportConversation()}
            />
          </div>

          {gmLive && canPreviewContext && (
            <details key={conversationId ?? 'new'} className="chat-pane__context">
              <summary>Next-turn context</summary>
              <div className="chat-pane__context-content" role="region" aria-label="Context details" tabIndex={0}>
                <dl>
                  <dt>Chat mode</dt>
                  <dd>GM</dd>
                  <dt>Campaign</dt>
                  <dd>
                    {selection.kind === 'selected' ? selection.campaign.name
                      : selection.kind === 'none' ? 'No campaign selected.'
                      : selection.kind === 'restoring' ? 'Waiting for the campaign to load.'
                      : 'Campaign unavailable for this turn.'}
                  </dd>
                  <dt>Chat files</dt>
                  <dd>
                    {attachments.length > 0 && (
                      <ul>{attachments.map(({ id, filename }) => <li key={id}>{filename}</li>)}</ul>
                    )}
                    {conversationId === null ? 'Start a thread to attach files.'
                      : currentAttachments?.status === 'unavailable' ? 'The attachment list is unavailable.'
                      : currentAttachments?.status !== 'ready' ? 'Checking this thread’s attachments…'
                      : attachments.length === 0 ? 'No files attached to this thread.' : null}
                  </dd>
                  <dt>Editing</dt>
                  <dd>{editTarget ? `${editTarget.title}${editTarget.field ? ` · ${editTarget.field}` : ''} (assistant edit only)`
                    : 'No document selected.'}</dd>
                </dl>
                <p>Chat files may inform the answer. Other sources are chosen when you send.</p>
              </div>
            </details>
          )}
        </div>

        {/* Composer */}
        {/* agent-forge-harness-764 × agent-forge-harness-4oz: the over-length
            counter is visible text and the field's accessible description
            (`aria-describedby`, beside `aria-invalid`), NOT a `role="status"`
            node. The single `.chat-pane__arrival` node above is this pane's one
            live region; a second one mounted together with its text is the shape
            4oz removed (and would not be reliably announced anyway).

            agent-forge-harness-8tt: crossing the bound IS announced, but through
            that same node (see the `wasOverLengthRef` effect above), never
            through this counter — this paragraph stays conditionally rendered,
            exactly as before, and is never itself a live region. */}
        {!showTools && overLength && (
          <p id={counterId} className="chat-pane__composer-message">
            {chatPromptCounterMessage(draftLength)}
          </p>
        )}
      </div>
      {showTools ? (
        <ToolComposer
          key={conversationId ?? scope?.key ?? 'new'}
          pins={pins.pins}
          onPinsChange={pins.savePins}
          availability={availability}
          capabilitiesFailed={checked && capabilities.tools === null}
          onRetryCapabilities={() => setAvailabilityAttempt((attempt) => attempt + 1)}
          campaignSelected={campaignId !== null}
          onChooseCampaign={layout === 'wide' ? undefined : openTavern}
          draft={drafts.draft}
          onDraftChange={drafts.setDraft}
          onChat={sendText}
          onInvoke={(command) => void handleToolSubmit(command)}
          editTarget={editTarget}
          editIssue={editIssue}
          composerRef={composerRef}
          focusRequest={focusRequest}
          attachmentControl={attachmentControl}
          onCustomiseOpenChange={onComposerDialogChange}
          onSlashAnnouncement={announceSlash}
          {...gate}
        />
      ) : (
      <div className="chat-pane__composer">
        {attachmentControl}
        <TextField
          ref={composerRef}
          multiline
          autoGrow
          rows={1}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Ask…"
          disabled={pending && !gmLive}
          aria-invalid={overLength || undefined}
          aria-describedby={overLength ? counterId : undefined}
          fullWidth
        />
        <IconButton
          icon="send"
          ariaLabel="Send message"
          onClick={handleSend}
          disabled={sendBlocked || draft.trim() === '' || overLength}
        />
      </div>
      )}
    </div>
  )
}
