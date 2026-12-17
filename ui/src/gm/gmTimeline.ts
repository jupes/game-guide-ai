/**
 * The GM thread's model (1kg.3.4): what the transcript reads, and how a stored
 * entry and a live turn become the same three lanes.
 *
 * **One model for both sources.** A turn hydrated from
 * `GET /conversations/{id}/timeline` and a turn this pane just sent through
 * `/chat` are mapped into the same `GmTurn`, and `GmThread` renders only that —
 * so a reload cannot show an answer differently from how it arrived.
 *
 * **Paging.** A timeline page may be short, or empty, while `next_cursor` is
 * still non-null (the contract's *Pagination*, the bead's 2026-09-25 note): the
 * walk follows the cursor through such pages and only a `null` cursor ends the
 * list. It stops early once it holds a full page's worth of entries — 100
 * (`HYDRATE_TARGET`, below), already about FOUR times the exchanges
 * `/messages` recalls (that endpoint's `HISTORY_LIMIT` is 50 rows, and one
 * exchange is a prompt row plus an answer row, so roughly 25 exchanges) —
 * agent-forge-harness-ffz (pr120 review L-2): this used to say "twice",
 * which undercounted by half. Reading further back than these 100 is
 * **Load earlier** (1kg.3.6): `useGmTimeline` keeps the cursor the initial
 * read stopped on and continues the same walk from it, prepending what it
 * finds above what is already drawn. The kept cursor lives only in memory
 * (X-7) — never in state, so it cannot be inspected between renders, and
 * never persisted.
 *
 * Privacy (X-7): prompts, briefs and answers are rendered and nothing else. A
 * React key is an entry id or a local counter, never text.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { getTimelinePage } from '../api'
import type { ChatMode, ChatResponse, TimelinePageResult } from '../api'
import type { Exchange } from '../chatMessages'
import { TIMELINE_PAGE_MAX_ITEMS } from './contracts'
import type { AttachedCueEntry, AttachedImageEntry, ChatAnswer, DocumentLink, EditInstruction, EditInvocation,
  ImageUse, TimelineEntry, TimelineItem, ToolInvocation } from './contracts'

export type LoadTimelinePageFn = (conversationId: string, cursor: string | null) => Promise<TimelinePageResult>

// ── The lanes ────────────────────────────────────────────────────────────────

/** A plain turn's outcome, as the lane shows it (RAIL-14). `answerable` and
 * `sources` are `null` when a turn predates the durable timeline and they were
 * never recorded — shown as unknown, never as grounded. `suggestions` are a
 * spell answer's usage ideas; a mode chip keeps the same conversation, so a
 * spell entry can be hydrated into this thread (agent-forge-harness-0ru). */
export type LaneAnswer = Pick<
  ChatAnswer,
  'text' | 'answerable' | 'sources' | 'spell_content' | 'stat_block' | 'suggestions'
>

export type AnswerState =
  /** Hydrated with no stored answer: the turn failed, or is running elsewhere. */
  | { state: 'none' }
  | { state: 'pending' }
  | { state: 'answered'; answer: LaneAnswer }
  | { state: 'failed'; message: string }

/**
 * One exchange of the GM thread: the GM's turn, then its outcome beneath it.
 * v1 has no player or table turns (E-5, NG-12), so there is no player-lane
 * member to render.
 */
export type GmTurn =
  /** RAIL-14. `prompt` is `null` only for an old answer whose prompt was never
   * recorded. `mode` is the entry's own mode — a chip switch keeps the same
   * conversation (agent-forge-harness-ffz / pr120 review L-3), so a turn
   * hydrated into the GM thread can be a stored Sage or Rules entry, not
   * only a `gm` one; a live turn (`turnFromExchange`) is always `gm`, since
   * that is the only channel that builds one. */
  | { kind: 'chat'; key: string; prompt: string | null; answer: AnswerState; mode: ChatMode }
  /** RAIL-9: a tool and a brief, never the slash string. `entryId` is `null`
   * for a run this client started that is not stored yet. `live` marks a run
   * the pending-work model holds (1kg.3.5, `pendingWork.ts`): its lane is
   * watched, not hydrated, and `lost` is RAIL-21's checking. A stored turn the
   * model does not hold has no `live`. */
  | {
      kind: 'tool'
      key: string
      entryId: string | null
      brief: string
      invocation: ToolInvocation
      live?: { lost: boolean }
    }
  /** An `opaque` entry or one this client cannot read: RAIL-24's placeholder (X-8). */
  | { kind: 'unreadable'; key: string }
  | {
      kind: 'edit'; key: string; document: DocumentLink; instruction: EditInstruction; invocation: EditInvocation
      scope: Extract<TimelineEntry, { entry_kind: 'edit' }>['scope']
      transport?: 'sending' | 'lost'
    }
  | { kind: 'attached_cue'; key: string; cueId: string }
  | { kind: 'attached_image'; key: string; entryId: string; assetId: string; use: ImageUse }
  /** A session boundary (1kg.3.5): not an exchange, drawn between them. */
  | DividerTurn

/**
 * A session boundary in the thread (1kg.3.5). The server writes one stored
 * `session_divider` entry per boundary into every live thread of the
 * session's campaign; its `created_at` is the boundary's own time, so it
 * sorts where the session started or ended, whenever the job ran. `span` is
 * a start and its own end with nothing drawn between them (I-10), keyed by
 * the start. `at` is always the ISO instant the entry carries.
 */
export type DividerTurn =
  | { kind: 'divider'; key: string; sessionId: string; boundary: 'start' | 'end'; at: string }
  | { kind: 'divider'; key: string; sessionId: string; boundary: 'span'; at: string; endedAt: string }

/** Every turn that is an exchange: the GM's turn, then its outcome. */
export type ExchangeTurn = Exclude<GmTurn, DividerTurn>

type ThreadAttachment = AttachedCueEntry | AttachedImageEntry
export function attachmentTurn(entry: ThreadAttachment): Extract<GmTurn, { kind: 'attached_cue' | 'attached_image' }> {
  if (entry.entry_kind === 'attached_image') {
    return { kind: 'attached_image', key: `entry:${entry.entry_id}`, entryId: entry.entry_id, assetId: entry.asset_id, use: entry.use }
  }
  return { kind: 'attached_cue', key: `entry:${entry.entry_id}`, cueId: entry.cue_id }
}

/** The divider's words, in one place for the design lane (agent-forge-harness-cub). */
export const DIVIDER_COPY = { start: 'Session started', end: 'Session ended', span: 'Session played' } as const

const DIVIDER_TIME = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })

/** A boundary's instant in the reader's own locale and zone (`GmThread`'s
 * default `formatTime`); the ISO string itself if it is not a date this
 * browser can read. */
export function formatDividerTime(iso: string): string {
  const date = new Date(iso)
  return Number.isFinite(date.getTime()) ? DIVIDER_TIME.format(date) : iso
}

/**
 * I-10: a `start` immediately followed by an `end` of the SAME session — a
 * session that left nothing in this thread — becomes one `span`, keyed by the
 * start. Nothing else collapses: not across a turn, not across two sessions,
 * and not a lone end (a thread created mid-session) or a lone start (a session
 * still live). Pure, and applied over the whole drawn list rather than a page,
 * so it re-derives correctly once Load earlier prepends the other half.
 */
export function collapseSessionSpans(turns: readonly GmTurn[]): GmTurn[] {
  const out: GmTurn[] = []
  for (let index = 0; index < turns.length; index += 1) {
    const turn = turns[index]
    const next = turns[index + 1]
    if (
      turn.kind === 'divider' &&
      turn.boundary === 'start' &&
      next !== undefined &&
      next.kind === 'divider' &&
      next.boundary === 'end' &&
      next.sessionId === turn.sessionId
    ) {
      out.push({ kind: 'divider', key: turn.key, sessionId: turn.sessionId, boundary: 'span', at: turn.at, endedAt: next.at })
      index += 1
      continue
    }
    out.push(turn)
  }
  return out
}

/** The stored entries, oldest first, as turns. A session divider is a divider
 * turn keyed by its entry id; `collapseSessionSpans` pairs a quiet session. */
export function turnsFromTimeline(items: readonly TimelineItem[]): GmTurn[] {
  const turns: GmTurn[] = []
  items.forEach((item, index) => {
    if (item.kind === 'unknown') {
      turns.push({ kind: 'unreadable', key: item.entry_id === null ? `unknown:${index}` : `entry:${item.entry_id}` })
      return
    }
    const entry = item.value
    const key = `entry:${entry.entry_id}`
    switch (entry.entry_kind) {
      case 'chat':
        turns.push({
          kind: 'chat',
          key,
          prompt: entry.prompt,
          answer: entry.answer === null ? { state: 'none' } : { state: 'answered', answer: entry.answer },
          mode: entry.mode,
        })
        return
      case 'tool':
        turns.push({ kind: 'tool', key, entryId: entry.entry_id, brief: entry.brief, invocation: entry.invocation })
        return
      case 'edit':
        turns.push({ kind: 'edit', key, document: entry.document, instruction: entry.instruction,
          invocation: entry.invocation, scope: entry.scope })
        return
      case 'attached_cue':
      case 'attached_image':
        turns.push(attachmentTurn(entry))
        return
      case 'opaque':
        turns.push({ kind: 'unreadable', key })
        return
      case 'session_divider':
        turns.push({ kind: 'divider', key, sessionId: entry.session_id, boundary: entry.boundary, at: entry.created_at })
        return
    }
  })
  return turns
}

/** `/chat`'s answer in the timeline's words, so a live turn renders as its reload will. */
export function answerFromResponse(response: ChatResponse): LaneAnswer {
  return {
    text: response.answer,
    answerable: response.answerable,
    sources: response.sources,
    spell_content: response.spell_content,
    stat_block: response.stat_block,
    suggestions: response.suggestions,
  }
}

/** A turn this pane sent, at whatever stage it has reached. Always `gm`: this
 * is only ever called for the GM channel's own live exchanges (ChatPane.tsx). */
export function turnFromExchange(exchange: Exchange): GmTurn {
  const key = `live:${exchange.id}`
  if (exchange.status === 'pending') {
    return { kind: 'chat', key, prompt: exchange.prompt, answer: { state: 'pending' }, mode: 'gm' }
  }
  if (exchange.status === 'error') {
    return { kind: 'chat', key, prompt: exchange.prompt, answer: { state: 'failed', message: exchange.error ?? '' }, mode: 'gm' }
  }
  return {
    kind: 'chat',
    key,
    prompt: exchange.prompt,
    answer: exchange.response ? { state: 'answered', answer: answerFromResponse(exchange.response) } : { state: 'none' },
    mode: 'gm',
  }
}

/**
 * The stored plain turns in the shape chat export writes today, so exporting a
 * GM thread still carries its history. What a turn never recorded is written as
 * today's recall writes it (`messagesFromHistory`). EXPORT-12 also writes
 * the separate typed entries, with documents as links.
 */
export function exchangesForExport(items: readonly TimelineItem[]): Exchange[] {
  const out: Exchange[] = []
  for (const item of items) {
    if (item.kind !== 'ok' || item.value.entry_kind !== 'chat') continue
    const { prompt, answer } = item.value
    out.push({
      id: out.length,
      prompt: prompt ?? '',
      status: 'done',
      ...(answer === null
        ? {}
        : { response: { answer: answer.text, sources: answer.sources ?? [], answerable: answer.answerable ?? true } }),
    })
  }
  return out
}

// ── Reading the timeline ─────────────────────────────────────────────────────

/** Where the first read stops: one full page of entries. */
export const HYDRATE_TARGET = TIMELINE_PAGE_MAX_ITEMS
/** A bound on one walk. The server bounds a run of empty pages; this only
 * stops a client spinning against one that does not. */
export const MAX_PAGES_PER_READ = 50

export type TimelineRead =
  | { kind: 'ok'; items: TimelineItem[]; cursor: string | null }
  | { kind: 'error'; message: string }

const INCOMPLETE_EXPORT = 'Could not export the full conversation. Try again.'

/**
 * The shared walk (1kg.3.4's initial hydrate and 1kg.3.6's Load earlier are
 * the same walk from a different starting cursor). Stops at `target` items,
 * at a `missing` conversation, or once only a `null` cursor is left to try —
 * never on a short or empty page, which is not the end of the list (the
 * contract's *Pagination*, the bead's 2026-09-25 note). The returned cursor
 * is where a later walk should resume. A server that repeats any cursor
 * already requested during this walk ends a partial read and fails an export.
 */
async function walkTimeline(
  conversationId: string,
  loadPage: LoadTimelinePageFn,
  startCursor: string | null,
  target: number,
  requireComplete = false,
): Promise<TimelineRead> {
  const newestFirst: TimelineItem[] = []
  const requested = new Set<string | null>()
  let cursor: string | null = startCursor
  for (let page = 0; page < MAX_PAGES_PER_READ; page += 1) {
    requested.add(cursor)
    const result = await loadPage(conversationId, cursor)
    // Nothing this user can read yet — a conversation made in the sidebar is
    // not on the server until its first turn.
    if (result.kind === 'missing') {
      if (requireComplete) return { kind: 'error', message: INCOMPLETE_EXPORT }
      cursor = null
      break
    }
    if (result.kind === 'error') return result
    if (requireComplete && result.page.conversation_id !== conversationId) return { kind: 'error', message: INCOMPLETE_EXPORT }
    newestFirst.push(...result.page.items)
    const next = result.page.next_cursor
    if (requireComplete && next !== null && requested.has(next)) return { kind: 'error', message: INCOMPLETE_EXPORT }
    if (next === null || requested.has(next)) {
      cursor = null
      break
    }
    cursor = next
    if (newestFirst.length >= target) break
  }
  if (requireComplete && cursor !== null) return { kind: 'error', message: INCOMPLETE_EXPORT }
  return { kind: 'ok', items: newestFirst.reverse(), cursor }
}

/** Export starts at the newest saved page and follows the cursor to its end. */
export async function readTimelineForExport(conversationId: string, loadPage: LoadTimelinePageFn): Promise<TimelineRead> {
  const read = await walkTimeline(conversationId, loadPage, null, Infinity, true)
  return read.kind === 'ok' ? { ...read, items: mergeEarlierItems([], read.items) } : read
}

/** The newest entries of a conversation, oldest first for display. */
export async function readTimeline(conversationId: string, loadPage: LoadTimelinePageFn): Promise<TimelineRead> {
  return walkTimeline(conversationId, loadPage, null, HYDRATE_TARGET)
}

/** One hop of Load earlier (1kg.3.6): continues the walk from the cursor the
 * last read (or the last Load earlier) stopped on. */
export const LOAD_EARLIER_TARGET = HYDRATE_TARGET

export async function readEarlierTimeline(
  conversationId: string,
  cursor: string,
  loadPage: LoadTimelinePageFn,
): Promise<TimelineRead> {
  return walkTimeline(conversationId, loadPage, cursor, LOAD_EARLIER_TARGET)
}

/** An item's stable identity for de-duplication, or `null` when it has none
 * (an unreadable entry the server never gave an id). */
function entryKeyOf(item: TimelineItem): string | null {
  return item.kind === 'ok' ? item.value.entry_id : item.entry_id
}

/**
 * Prepends `older` above `existing`, oldest first — and never draws a turn
 * already on screen (1kg.3.6): correct cursor bookkeeping should already
 * make the two runs disjoint, but this is the one place that would notice if
 * it didn't. An item with no id (an unreadable entry) is never treated as a
 * duplicate of another — there is nothing to compare it by.
 */
export function mergeEarlierItems(
  existing: readonly TimelineItem[],
  older: readonly TimelineItem[],
): TimelineItem[] {
  const seen = new Set<string>()
  for (const item of existing) {
    const key = entryKeyOf(item)
    if (key !== null) seen.add(key)
  }
  const deduped: TimelineItem[] = []
  for (const item of older) {
    const key = entryKeyOf(item)
    if (key !== null) {
      if (seen.has(key)) continue
      seen.add(key)
    }
    deduped.push(item)
  }
  return [...deduped, ...existing]
}

export interface GmTimeline {
  /** Oldest first. */
  items: readonly TimelineItem[]
  loading: boolean
  /** A failed read: a system message above a thread that still works (§12.2). */
  error: string | null
  /** An older page exists to walk to (1kg.3.6): the kept cursor is non-null. */
  hasEarlier: boolean
  /** A Load earlier walk is in flight. */
  loadingEarlier: boolean
  /** A failed Load earlier walk (§12.2). STATE-1: `items` is untouched. */
  earlierError: string | null
  /** Continues the walk from the kept cursor, prepending older entries above
   * what is already drawn. Retries in place on a previous failure (§12.2's
   * GM-thread row) — a no-op while one is already in flight or none remain. */
  loadEarlier: () => void
  addAttachment: (entry: ThreadAttachment, targetThread?: string) => void
  /** Acknowledged attachments that the server page has yet to include. */
  recentAttachments: readonly AttachmentReceipt[]
}

interface AttachmentReceipt {
  readonly entry: ThreadAttachment
  readonly receivedAt: number
}

/** The part of `GmTimeline` that is plain state; `loadEarlier` is bound fresh
 * on every call so it always closes over the current scope. */
type TimelineSnapshot = Omit<GmTimeline, 'loadEarlier' | 'addAttachment' | 'recentAttachments'>

interface TimelineState extends TimelineSnapshot {
  scopeId: string | null
}

const NO_TIMELINE: TimelineSnapshot = {
  items: [],
  loading: false,
  error: null,
  hasEarlier: false,
  loadingEarlier: false,
  earlierError: null,
}
const LOADING: TimelineSnapshot = {
  items: [],
  loading: true,
  error: null,
  hasEarlier: false,
  loadingEarlier: false,
  earlierError: null,
}
const NOOP = (): void => {}
const NO_RECENT_ATTACHMENTS: readonly AttachmentReceipt[] = []

/**
 * The stored thread of the open conversation, read when it opens. `enabled` is
 * false outside the GM channel, where nothing is fetched. Acknowledged
 * attachments are kept only for the open conversation.
 */
export function useGmTimeline(
  conversationId: string | null,
  enabled: boolean,
  loadPage: LoadTimelinePageFn = getTimelinePage,
): GmTimeline {
  const scope = enabled ? conversationId : null
  const [state, setState] = useState<TimelineState>({ scopeId: null, ...NO_TIMELINE })
  const [newAttachments, setNewAttachments] = useState<{ id: string; items: readonly AttachmentReceipt[] } | null>(null)
  if (newAttachments !== null && newAttachments.id !== scope) setNewAttachments(null)
  const recentAttachments = useMemo(() => {
    if (newAttachments?.id !== scope) return NO_RECENT_ATTACHMENTS
    const present = new Set(state.scopeId === scope ? state.items.map(entryKeyOf) : [])
    return newAttachments.items.filter(({ entry }) => !present.has(entry.entry_id))
  }, [newAttachments, scope, state.scopeId, state.items])
  const addAttachment = useCallback((entry: ThreadAttachment, targetThread = scope) => {
    if (targetThread === null) return
    const receivedAt = Date.now()
    setNewAttachments((current) => {
      const before = current?.id === targetThread ? current.items : []
      if (before.some((item) => item.entry.entry_id === entry.entry_id)) return current
      return { id: targetThread, items: [...before, { entry, receivedAt }] }
    })
  }, [scope])
  // Load earlier's cursor and in-flight guard live only in memory (X-7),
  // never in state or persisted — so neither a rerender nor a stale promise
  // can smear them across a conversation switch. `generationRef` counts the
  // hydrate effect's reads: each one resets the cursor and the guard, and a
  // Load earlier walk only lands in the generation it started in. A scope
  // string is not enough — A → B → A returns to the same string while the
  // first visit's walk is still out (review M1).
  const generationRef = useRef(0)
  const cursorRef = useRef<string | null>(null)
  const loadingEarlierRef = useRef(false)

  useEffect(() => {
    generationRef.current += 1
    cursorRef.current = null
    loadingEarlierRef.current = false
    if (scope === null) return
    let cancelled = false
    void readTimeline(scope, loadPage).then(
      (read) => {
        if (cancelled) return
        if (read.kind === 'ok') cursorRef.current = read.cursor
        setState(
          read.kind === 'ok'
            ? {
                scopeId: scope,
                items: read.items,
                loading: false,
                error: null,
                hasEarlier: read.cursor !== null,
                loadingEarlier: false,
                earlierError: null,
              }
            : {
                scopeId: scope,
                items: [],
                loading: false,
                error: read.message,
                hasEarlier: false,
                loadingEarlier: false,
                earlierError: null,
              },
        )
      },
      // A rejecting loader degrades like an error result.
      (err: unknown) => {
        if (cancelled) return
        setState({
          scopeId: scope,
          items: [],
          loading: false,
          error: err instanceof Error ? err.message : 'Message history unavailable.',
          hasEarlier: false,
          loadingEarlier: false,
          earlierError: null,
        })
      },
    )
    return () => {
      cancelled = true
    }
  }, [scope, loadPage])

  const loadEarlier = useCallback(() => {
    if (scope === null || loadingEarlierRef.current) return
    const cursor = cursorRef.current
    if (cursor === null) return
    const generation = generationRef.current
    loadingEarlierRef.current = true
    setState((prev) => (prev.scopeId === scope ? { ...prev, loadingEarlier: true, earlierError: null } : prev))
    void readEarlierTimeline(scope, cursor, loadPage).then(
      (read) => {
        // Superseded by a newer read (a switch, or a switch and back): the
        // hydrate effect has already reset the cursor and the guard for it,
        // and this answer belongs to nothing still on screen. The guard is
        // left alone — it is the newer read's now, and may be holding a walk
        // of its own.
        if (generationRef.current !== generation) return
        loadingEarlierRef.current = false
        if (read.kind === 'error') {
          setState((prev) => (prev.scopeId === scope ? { ...prev, loadingEarlier: false, earlierError: read.message } : prev))
          return
        }
        cursorRef.current = read.cursor
        setState((prev) =>
          prev.scopeId === scope
            ? {
                ...prev,
                items: mergeEarlierItems(prev.items, read.items),
                hasEarlier: read.cursor !== null,
                loadingEarlier: false,
                earlierError: null,
              }
            : prev,
        )
      },
      (err: unknown) => {
        if (generationRef.current !== generation) return
        loadingEarlierRef.current = false
        setState((prev) =>
          prev.scopeId === scope
            ? { ...prev, loadingEarlier: false, earlierError: err instanceof Error ? err.message : 'Message history unavailable.' }
            : prev,
        )
      },
    )
  }, [scope, loadPage])

  if (scope === null) return { ...NO_TIMELINE, loadEarlier: NOOP, addAttachment, recentAttachments }
  return { ...(state.scopeId === scope ? state : LOADING), loadEarlier, addAttachment, recentAttachments }
}
