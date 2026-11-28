/**
 * ChatPane — the signed-in product. Everything a user actually does happens
 * here, and until agent-forge-harness-27h none of it had a story.
 *
 * Every seam is a prop, so nothing here touches the network: `post`,
 * `loadHistory`, `getAttachments` and `uploadAttachment` are all injected.
 */
import type { Meta, StoryObj } from '@storybook/react-vite'
import { expect, fn, userEvent, waitFor, within } from 'storybook/test'

import { tabTo } from '../../.storybook/keyboard'
import { withShell } from '../../.storybook/shellHarness'
import { atViewport, expectViewport } from '../../.storybook/viewports'
import { ChatPane } from './ChatPane'
import type { GetAttachmentsFn } from './ChatPane'
import type { Attachment, ChatResponse, ChatResult, MessagesResult, Source, StoredMessage } from '../api'
import type { LoadHistoryFn, PostFn } from '../useChat'
import type { TimelineItem } from '../gm/contracts'
import { HYDRATE_TARGET } from '../gm/gmTimeline'
import type { LoadTimelinePageFn } from '../gm/gmTimeline'
import { chatEntry, manyChatEntries, pagedTimeline, toolEntry } from '../gm/threadFixtures'

// ── Fixtures ─────────────────────────────────────────────────────────────────

const SOURCES: Source[] = [
  {
    book: "Player's Handbook",
    chapter: 'Chapter 11: Spells',
    section: 'Shield',
    entity: 'Shield',
    page: 275,
    snippet: 'An invisible barrier of magical force appears and protects you.',
  },
  {
    book: "Player's Handbook",
    chapter: 'Chapter 9: Combat',
    section: 'Reactions',
    entity: null,
    page: 190,
    snippet: 'Certain special abilities, spells, and situations allow you to take a special action called a reaction.',
  },
]

function answer(over: Partial<ChatResponse> = {}): ChatResponse {
  return {
    answer:
      'Shield is a **reaction**, cast when you are hit by an attack or targeted by *magic missile*. It gives +5 AC, including against the triggering attack.',
    sources: SOURCES,
    answerable: true,
    ...over,
  }
}

// Each seam gets a typed factory. `satisfies Meta<…>` narrows whatever the
// meta's own args happen to be, so an inline arrow in a story would be checked
// against that narrowed literal rather than against the prop's real union.
const never: PostFn = () => new Promise<ChatResult>(() => {})
const neverHistory: LoadHistoryFn = () => new Promise(() => {})

function answers(result: ChatResult): PostFn {
  return async () => result
}

function history(messages: StoredMessage[]): LoadHistoryFn {
  return async () => ({ kind: 'ok', messages })
}

function historyFails(message: string): LoadHistoryFn {
  return async () => ({ kind: 'error', message })
}

function attached(rows: Attachment[]): GetAttachmentsFn {
  return async () => ({ kind: 'ok', attachments: rows })
}

function turn(id: number, prompt: string, reply: string): StoredMessage[] {
  return [
    { id, role: 'user', content: prompt, mode: 'sage', created_at: '2026-09-18T19:02:00Z' },
    { id: id + 1, role: 'assistant', content: reply, mode: 'sage', created_at: '2026-09-18T19:02:04Z' },
  ]
}

function attachment(over: Partial<Attachment> = {}): Attachment {
  return {
    id: 1,
    filename: 'session-14-notes.md',
    content_type: 'text/markdown',
    chars: 4_210,
    created_at: '2026-09-18T18:00:00Z',
    ...over,
  }
}

/** The GM channel's history (1kg.3.4): by default, nothing stored yet. */
const noTimeline: LoadTimelinePageFn = async () => ({ kind: 'missing' })

const meta = {
  title: 'Shell/ChatPane',
  component: ChatPane,
  tags: ['autodocs'],
  parameters: { layout: 'fullscreen' },
  args: {
    post: answers({ kind: 'ok', response: answer() }),
    loadHistory: history([]),
    loadTimeline: noTimeline,
    getAttachments: attached([]),
    uploadAttachment: async () => ({ kind: 'ok', attachment: attachment() }),
  },
  decorators: [
    // The pane is `height: 100%` and its feed is the scroller, so it needs a
    // bounded parent exactly as WorkspaceShell gives it. Without one the feed
    // grows instead of scrolling, and the autoscroll states cannot happen.
    (Story) => (
      <div style={{ height: 480, display: 'flex' }}>
        <Story />
      </div>
    ),
    withShell({ conversations: [{ mode: 'sage' }], selected: 0 }),
  ],
} satisfies Meta<typeof ChatPane>

export default meta
type Story = StoryObj<typeof meta>

// ── Empty and loading ────────────────────────────────────────────────────────

/** Nothing said yet. The prompt is per-channel, so it names who you are asking. */
export const EmptySage: Story = {
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('Ask the Sage…')).toBeInTheDocument()
    await expect(canvas.getByRole('button', { name: 'Send message' })).toBeDisabled()
  },
}

export const EmptyGmChannel: Story = {
  decorators: [withShell({ mode: 'gm', conversations: [{ mode: 'gm' }], selected: 0 })],
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('Ask the Game Master…')).toBeInTheDocument()
  },
}

/**
 * Recalling stored history. Visible text, not a live region — a spinner
 * with no words would still be wrong, but agent-forge-harness-swg (pr116
 * M-1) removed this message's OWN `role="status"`: it used to be a SECOND
 * live region, mounted together with its text, alongside the pane's one
 * announcer below. That announcer (`.chat-pane__arrival`, agent-forge-
 * harness-ekf) stays present for the pane's whole life and empty while
 * history is recalling — a recall announces nothing, same as a
 * conversation switch (ChatPane.test.tsx E6).
 */
export const LoadingHistory: Story = {
  args: { loadHistory: neverHistory },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('Recalling the conversation…')).toBeInTheDocument()

    // The recall message itself is not a live region — findByRole would
    // never resolve for it, so assert its absence directly.
    const transcript = canvas.getByRole('region', { name: 'Conversation' })
    await expect(within(transcript).queryByRole('status')).toBeNull()

    const arrival = canvasElement.querySelector('.chat-pane__arrival')
    await expect(arrival).toHaveAttribute('role', 'status')
    await expect(arrival).toHaveTextContent('')

    // Exactly one live region anywhere in the pane while recalling (counts
    // every form, not just `role="status"` — agent-forge-harness-swg pr116 M-2).
    await expect(
      canvasElement.querySelectorAll('[role="status"],[role="alert"],[role="log"],[aria-live]'),
    ).toHaveLength(1)
  },
}

/** Recall failed. Recoverable: the thread just starts empty, and says why. */
export const HistoryUnavailable: Story = {
  args: { loadHistory: historyFails("Couldn't load this conversation's history.") },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(
      await canvas.findByText("Couldn't load this conversation's history."),
    ).toBeInTheDocument()
  },
}

/** Recalled history, rendered as prior turns. */
export const WithRecalledHistory: Story = {
  args: {
    loadHistory: history([
      ...turn(1, 'How does grappling work?', 'Grappling is an attack replacement: you make a Strength (Athletics) check contested by the target.'),
      ...turn(3, 'Can I grapple something larger?', 'Only up to one size larger than you.'),
    ]),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('How does grappling work?')).toBeInTheDocument()
    await expect(canvas.getByText(/only up to one size larger/i)).toBeInTheDocument()
  },
}

/**
 * agent-forge-harness-27h, rework 1 — the transcript is a NAMED REGION, and
 * deliberately not a live region.
 *
 * The measured defect was `scrollable-region-focusable`: the feed is the
 * scroller and nothing inside it was focusable, so a keyboard-only reader could
 * not scroll back through their own conversation. The fix is a tab stop plus
 * the accessible name a focusable region needs — `role="region"` +
 * `aria-label`, and nothing beyond that.
 *
 * It is NOT `role="log"`. `log` carries an implicit `aria-live="polite"` over
 * everything inside it, the user's own prompts included; and because
 * `WorkspaceShell` mounts `ChatPane` with no `key` while `useChat` swaps
 * `exchanges` in place, switching conversations would MUTATE that live region
 * rather than remount it — a recalled history announced as though it had just
 * arrived. Axe has no rule for any of this in either direction, so the role is
 * pinned here by name: put `log` back and this story is the only thing in the
 * repository that goes red.
 */
export const TranscriptIsANamedRegionNotALiveRegion: Story = {
  args: {
    loadHistory: history(
      turn(1, 'What does a shield spell stop?', 'The triggering attack, and *magic missile*.'),
    ),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await canvas.findByText('What does a shield spell stop?')

    const feed = canvas.getByRole('region', { name: 'Conversation' })
    await expect(feed).toHaveClass('chat-pane__exchanges')
    await expect(feed).toHaveAttribute('role', 'region')
    await expect(feed).toHaveAttribute('tabindex', '0')

    // The TRANSCRIPT is not a live region — not implicitly (no `log` role on
    // it or around it) and not explicitly (no `aria-live` on it or on an
    // ancestor). Deliberately scoped to the transcript rather than to the
    // whole pane: a targeted `role="status"` announcement elsewhere in
    // ChatPane is the RIGHT answer to agent-forge-harness-ekf, and this story
    // must not stand in its way.
    await expect(feed.querySelector('[role="log"]')).toBeNull()
    await expect(feed.closest('[role="log"]')).toBeNull()
    await expect(feed.closest('[aria-live]')).toBeNull()

    // …and the stop is a real one. `tabTo` uses Tab presses, so this fails if
    // the transcript ever drops back out of the tab order.
    await tabTo(feed)
  },
}

// ── Sending ──────────────────────────────────────────────────────────────────

/**
 * Sent by keyboard alone: Tab to the composer, type, press Enter. Enter sends
 * and Shift+Enter is a newline — the composer contract.
 *
 * Reached with real Tab presses (`tabTo`), not `field.focus()`: "by keyboard
 * alone" is a claim about the TAB ORDER, and a scripted `.focus()` would keep
 * this story green on a composer no keyboard could get to.
 */
export const SentByKeyboard: Story = {
  args: { post: fn(async () => ({ kind: 'ok', response: answer() })) as PostFn },
  play: async ({ args, canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    await tabTo(field)

    await userEvent.keyboard('Does shield stop magic missile?{Enter}')

    await expect(args.post).toHaveBeenCalledTimes(1)
    await expect(canvas.getByText('Does shield stop magic missile?')).toBeInTheDocument()
    const sources = await canvas.findByText('2 sources', { selector: 'summary' })
    // The draft is cleared, so the next question starts empty.
    await expect(field).toHaveValue('')
    // userEvent.tab skips native summary elements. Keep keyboard modality for the paint check.
    sources.focus()
    await expect(sources).toHaveFocus()
    await expect(sources.matches(':focus-visible')).toBe(true)
    const card = sources.closest<HTMLElement>('.chat-pane__sources')
    if (!card) throw new Error('Expected the ordinary chat Sources card')
    const style = getComputedStyle(sources)
    const width = Number.parseFloat(style.outlineWidth)
    await expect(style.outlineStyle).not.toBe('none')
    await expect(width).toBeGreaterThan(0)
    // The card clips at the inside of its border. The full focus ring must fit there.
    const ring = width + Number.parseFloat(style.outlineOffset)
    const rect = sources.getBoundingClientRect()
    const bounds = card.getBoundingClientRect()
    const left = bounds.left + card.clientLeft
    const top = bounds.top + card.clientTop
    await expect(Math.max(left - (rect.left - ring), top - (rect.top - ring),
      rect.right + ring - (left + card.clientWidth), rect.bottom + ring - (top + card.clientHeight)))
      .toBeLessThanOrEqual(0.5)
  },
}

/** Shift+Enter writes a newline instead of sending. */
export const ShiftEnterIsANewline: Story = {
  args: { post: fn(async () => ({ kind: 'ok', response: answer() })) as PostFn },
  play: async ({ args, canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('first line{Shift>}{Enter}{/Shift}second line')
    await expect(args.post).not.toHaveBeenCalled()
    await expect(field).toHaveValue('first line\nsecond line')
  },
}

/**
 * The turn is in flight. The animated dots are decoration and aria-hidden; the
 * status text is the real affordance and stays for assistive tech.
 */
export const AwaitingAnswer: Story = {
  args: { post: never },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('What happens on a critical hit?{Enter}')
    await expect(await canvas.findByText('Consulting the tomes…')).toBeInTheDocument()
    await expect(canvas.getByRole('button', { name: 'Send message' })).toBeDisabled()
  },
}

/** The service refused. The failure is attached to the turn that caused it. */
export const AnswerFailed: Story = {
  args: {
    post: answers({
      kind: 'error',
      message: 'The service is busy right now — try again in a moment.',
      outcome: 'throttled',
      retryable: true,
    }),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('Anything?{Enter}')
    await expect(
      await canvas.findByText('The service is busy right now — try again in a moment.'),
    ).toBeInTheDocument()
  },
}

/**
 * agent-forge-harness-ekf (E2, E3) — the arrival announcer. A SEPARATE,
 * persistent `role="status"` node outside the transcript changes to the
 * fixed phrase "Answer received" the moment the turn settles — never the
 * answer's own text (E3: the answer already appears once, in the
 * transcript; echoing it in the announcer would be a SECOND match for
 * every Playwright `getByText` locator that asserts it, in CI, where that
 * cannot be reproduced).
 */
export const AnswerArrivalIsAnnounced: Story = {
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()

    const arrival = canvasElement.querySelector('.chat-pane__arrival')
    await expect(arrival).toHaveTextContent('')

    await userEvent.keyboard('Does shield stop magic missile?{Enter}')
    // Never a bare synchronous read (§8.6): the resolved promise's settle
    // and re-render land in a microtask.
    await waitFor(() => expect(arrival).toHaveTextContent('Answer received'))
    // Same element throughout — this node is never remounted.
    await expect(canvasElement.querySelector('.chat-pane__arrival')).toBe(arrival)
    // The answer's own text still appears exactly once (E3) — a plain
    // substring outside the markdown-rendered bold/italic spans.
    await expect(
      canvas.getAllByText(/It gives \+5 AC, including against the triggering attack\./),
    ).toHaveLength(1)
  },
}

/**
 * agent-forge-harness-ekf (E7) — the hardest case (§8.1 of the alignment
 * doc). Sending with NO conversation open: the server mints one, this pane
 * adopts it (`onConversationAdopted`), and falls into `loadingHistory` while
 * the recall re-seeds the thread with NEW exchange ids the pane cannot
 * compare against the pending one it sent. The announcement must survive
 * that recall — it fired at the SETTLE, not from a same-id comparison this
 * pane cannot make.
 *
 * Uses `withShell()` with NO selected conversation — the real, STATEFUL
 * adoption path (never a frozen `vi.fn()` `setConversationId`, which proves
 * nothing about production, §8.1) — and a DEFERRED `loadHistory` this play
 * function releases itself, so the adoption, the settle and the recall do
 * NOT land in the same microtask (§8.6): the announcement is asserted
 * BEFORE the recall resolves, and again AFTER, on the SAME element.
 */
const adoptedConversationHistory = (() => {
  let release!: (result: MessagesResult) => void
  const loadHistory: LoadHistoryFn = () => new Promise((res) => { release = res })
  return { loadHistory, release: (result: MessagesResult) => release(result) }
})()

export const FirstAnswerOfAnAdoptedConversationStaysAnnounced: Story = {
  decorators: [withShell()],
  args: {
    post: answers({
      kind: 'ok',
      response: answer({ conversation_id: 'srv-minted-9f2' }),
    }),
    loadHistory: adoptedConversationHistory.loadHistory,
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('Does shield stop magic missile?{Enter}')

    const arrival = canvasElement.querySelector('.chat-pane__arrival')
    await waitFor(() => expect(arrival).toHaveTextContent('Answer received'))

    // Release the recall the settle set off. It re-seeds the thread with a
    // DIFFERENT exchange id than the one this pane sent under.
    adoptedConversationHistory.release({
      kind: 'ok',
      messages: turn(1, 'Does shield stop magic missile?', 'Shield stops the triggering attack.'),
    })
    await canvas.findByText('Shield stops the triggering attack.')

    // The recalled turn's commit is on screen, but work that commit
    // scheduled (a passive effect, or a microtask queued from one) may not
    // have run yet. A bare read here races a clear made after the recall
    // settles and passes against it, so let that work drain first.
    await new Promise((resolve) => setTimeout(resolve, 100))

    // Still the same node, still reading the same text — the recall did not
    // clear it.
    await expect(canvasElement.querySelector('.chat-pane__arrival')).toBe(arrival)
    await expect(arrival).toHaveTextContent('Answer received')
  },
}

// ── Answer shapes ────────────────────────────────────────────────────────────

/** Spell channel: prose, the structured card and the three usage suggestions. */
export const SpellAnswer: Story = {
  decorators: [withShell({ mode: 'spell', conversations: [{ mode: 'spell' }], selected: 0 })],
  args: {
    post: answers({
      kind: 'ok',
      response: answer({
        answer: '**Shield** is a 1st-level abjuration, cast as a reaction.',
        spell_content: {
          name: 'Shield',
          level: 1,
          school: 'Abjuration',
          casting_time: '1 reaction',
          range: 'Self',
          duration: '1 round',
          components: { v: true, s: true, m: null },
          description: 'An invisible barrier of magical force appears and protects you.',
          higher_levels: null,
          classes: ['Sorcerer', 'Wizard'],
          concentration: false,
          ritual: false,
        },
        suggestions: [
          { style: 'practical', text: 'Hold your reaction when you expect a rogue’s sneak attack.' },
          { style: 'roleplay', text: 'Describe the barrier in your character’s own sigil.' },
          { style: 'wacky', text: 'Catch a thrown pie. It still counts.' },
        ],
      }),
    }),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('Tell me about shield{Enter}')
    await expect(await canvas.findByText('Practical')).toBeInTheDocument()
    await expect(canvas.getByText('Wacky')).toBeInTheDocument()
  },
}

/**
 * GM channel, unanswerable from the corpus: the answer is invented, and it is
 * labelled as invented rather than passed off as grounded.
 */
export const GmCreativeAnswer: Story = {
  decorators: [withShell({ mode: 'gm', conversations: [{ mode: 'gm' }], selected: 0 })],
  args: {
    post: answers({
      kind: 'ok',
      response: answer({
        answer: 'The innkeeper is a retired sapper who lost three fingers to a glyph she still will not describe.',
        sources: [],
        answerable: false,
      }),
    }),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('Who runs the inn?{Enter}')
    await expect(await canvas.findByText(/Creative — may include invented content/)).toBeInTheDocument()
  },
}

/**
 * A GM thread reopened (1kg.3.4): hydrated from the typed timeline — a plain
 * turn answered in the assistant lane, with its card compact, and a stored tool
 * turn whose run is checked on rather than re-run.
 */
export const GmThreadHydrated: Story = {
  decorators: [withShell({ mode: 'gm', conversations: [{ mode: 'gm' }], selected: 0 })],
  args: {
    loadTimeline: pagedTimeline([[toolEntry({ entry_id: 'ent_2' }), chatEntry({ entry_id: 'ent_1' })]]),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('Give me a drowned guardian for the marsh.')).toBeVisible()
    await expect(canvas.getByText(/Creative — may include invented content/)).toBeVisible()
    await expect(canvas.getByText('AC 16')).toBeVisible()
    await expect(canvas.getByText('Checking on Monster…')).toBeVisible()
  },
}

/**
 * A GM thread with older pages behind its first, each taking a moment to
 * arrive as it would over the network. The wait matters: Chromium drops focus
 * off a button the walk has disabled only once a frame has run, so a loader
 * that answered on the next microtask would hide the focus restore's scroll.
 */
function slowPagedTimeline(pages: readonly (readonly TimelineItem[])[]): LoadTimelinePageFn {
  const load = pagedTimeline(pages)
  return async (conversationId, cursor) => {
    if (cursor !== null) await new Promise((resolve) => setTimeout(resolve, 200))
    return load(conversationId, cursor)
  }
}

/** A full window of turns sharing one prompt, numbered from `offset`. */
function gmPage(offset: number, prompt: string): TimelineItem[] {
  return manyChatEntries(HYDRATE_TARGET, offset, { prompt })
}

function gmFeed(canvasElement: HTMLElement): { feed: HTMLElement; exchanges: () => HTMLElement[] } {
  const feed = canvasElement.querySelector('.chat-pane__exchanges')
  if (!(feed instanceof HTMLElement)) throw new Error('no chat feed')
  return { feed, exchanges: () => Array.from(feed.querySelectorAll<HTMLElement>('.gm-thread__exchange')) }
}

/** Where `row` sits in the feed's viewport, in whole pixels. */
function offsetIn(feed: HTMLElement, row: Element): number {
  return Math.round(row.getBoundingClientRect().top - feed.getBoundingClientRect().top)
}

/** The reader scrolls up to the top of the thread, where Load earlier is. */
async function scrollToTop(canvasElement: HTMLElement, feed: HTMLElement): Promise<void> {
  feed.scrollTop = 0
  feed.dispatchEvent(new Event('scroll'))
  // The pane has seen the reader leave the bottom, so it will not follow the
  // walk's new content down there.
  await within(canvasElement).findByRole('button', { name: /jump to latest/i })
}

/**
 * Load earlier by mouse (1kg.3.6, PR #136 review H1). The older turns arrive
 * above what the reader was looking at, and that content holds still — both
 * while pages remain (focus goes back to the control a browser dropped it
 * from, without scrolling there) and on the last page (focus goes to the
 * first turn that arrived, without scrolling there). Runs in real Chromium,
 * where focus() scrolls its target into view; jsdom never scrolls.
 */
export const LoadEarlierByMouseHoldsTheReadersPlace: Story = {
  decorators: [withShell({ mode: 'gm', conversations: [{ mode: 'gm' }], selected: 0 })],
  args: {
    loadTimeline: slowPagedTimeline([
      gmPage(200, 'A newer question'),
      gmPage(100, 'An older question'),
      gmPage(0, 'The oldest question'),
    ]),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const { feed, exchanges } = gmFeed(canvasElement)
    await waitFor(() => expect(exchanges()).toHaveLength(HYDRATE_TARGET))

    for (const last of [false, true]) {
      await scrollToTop(canvasElement, feed)
      const anchor = exchanges()[0]
      const before = offsetIn(feed, anchor)
      await userEvent.click(canvas.getByRole('button', { name: 'Load earlier' }))
      await waitFor(() => expect(exchanges()).toHaveLength((last ? 3 : 2) * HYDRATE_TARGET))
      if (last) {
        await waitFor(() => expect(exchanges()[0]).toHaveFocus())
        await expect(canvas.queryByRole('button', { name: 'Load earlier' })).not.toBeInTheDocument()
      } else {
        await waitFor(() => expect(canvas.getByRole('button', { name: 'Load earlier' })).toHaveFocus())
      }
      await expect(Math.abs(offsetIn(feed, anchor) - before)).toBeLessThanOrEqual(1)
    }
  },
}

/**
 * Load earlier by keyboard on the last page (1kg.3.7): focus goes to the
 * first turn that arrived, and that turn is scrolled into view, so the focus
 * ring the keyboard reader follows is on screen rather than far above it.
 */
export const LoadEarlierByKeyboardHandsFocusToTheOldestTurn: Story = {
  decorators: [withShell({ mode: 'gm', conversations: [{ mode: 'gm' }], selected: 0 })],
  args: {
    loadTimeline: slowPagedTimeline([gmPage(100, 'A newer question'), gmPage(0, 'The oldest question')]),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const { feed, exchanges } = gmFeed(canvasElement)
    await waitFor(() => expect(exchanges()).toHaveLength(HYDRATE_TARGET))
    await scrollToTop(canvasElement, feed)
    const button = canvas.getByRole('button', { name: 'Load earlier' })
    await tabTo(button, 60)
    await userEvent.keyboard('{Enter}')
    await waitFor(() => expect(exchanges()).toHaveLength(2 * HYDRATE_TARGET))
    const oldest = exchanges()[0]
    await expect(oldest).toHaveTextContent('The oldest question')
    await waitFor(() => expect(oldest).toHaveFocus())
    const top = offsetIn(feed, oldest)
    await expect(top).toBeGreaterThanOrEqual(-1)
    await expect(top).toBeLessThan(feed.clientHeight)
  },
}

/** Dice notation in an answer is lifted out into a DiceRoll. */
export const DiceInTheAnswer: Story = {
  args: {
    post: answers({
      kind: 'ok',
      // The parser wants the model's reported total, not just the notation.
      response: answer({ answer: 'You rolled 1d20+3 = 18 for the Stealth check.', sources: [] }),
    }),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('Roll stealth{Enter}')
    await expect(await canvas.findByText('d20 + 3')).toBeInTheDocument()
  },
}

/** A thread long enough to scroll, which is where the autoscroll rule lives. */
export const LongConversation: Story = {
  args: {
    loadHistory: history(
      Array.from({ length: 10 }, (_, i) =>
        turn(
          i * 2 + 1,
          `Question ${i + 1}: what happens if the party ignores the obvious warning?`,
          `Answer ${i + 1}. ${'The corridor narrows, and the air tastes of iron. '.repeat(4)}`,
        ),
      ).flat(),
    ),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText(/Answer 10\./)).toBeInTheDocument()
  },
}

/**
 * The reader has scrolled back through history. "Jump to latest" is a real
 * button, not a floating decoration, so it is reachable and announced.
 */
export const ScrolledAwayFromLatest: Story = {
  args: {
    loadHistory: history(
      Array.from({ length: 10 }, (_, i) =>
        turn(i * 2 + 1, `Question ${i + 1}`, `Answer ${i + 1}. ${'Long enough to scroll. '.repeat(10)}`),
      ).flat(),
    ),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await canvas.findByText(/Answer 10\./)
    const feed = canvasElement.querySelector('.chat-pane__exchanges')
    if (feed instanceof HTMLElement) {
      feed.scrollTop = 0
      feed.dispatchEvent(new Event('scroll'))
    }
    const jump = await canvas.findByRole('button', { name: /jump to latest/i })
    jump.focus()
    await userEvent.keyboard('{Enter}')
    await expect(canvas.queryByRole('button', { name: /jump to latest/i })).not.toBeInTheDocument()
  },
}

// ── Attachments ──────────────────────────────────────────────────────────────

/** Files already attached to this conversation, as metadata chips. */
export const WithAttachments: Story = {
  args: {
    getAttachments: attached([
      attachment(),
      attachment({ id: 2, filename: 'the-drowned-shrine.pdf', content_type: 'application/pdf' }),
    ]),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('session-14-notes.md')).toBeInTheDocument()
    await expect(canvas.getByText('the-drowned-shrine.pdf')).toBeInTheDocument()
  },
}

/** No conversation open: there is nothing to attach a file to. */
export const AttachDisabledWithoutConversation: Story = {
  decorators: [withShell()],
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(canvas.getByRole('button', { name: 'Attach file' })).toBeDisabled()
  },
}

/**
 * agent-forge-harness-vnx (V2) — the next real Tab stop after "Export chat"
 * is the visible "Attach file" button, not the hidden file input. Uses the
 * meta's own decorator (a conversation selected — R-11): the button is
 * `disabled={conversationId === null}`, which itself removes it from the tab
 * order, so a bare `withShell()` here would prove nothing.
 */
export const TabOrderSkipsTheHiddenFileInput: Story = {
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const exportButton = await canvas.findByRole('button', { name: 'Export chat' })
    await tabTo(exportButton)
    await userEvent.tab()
    await expect(canvas.getByRole('button', { name: 'Attach file' })).toHaveFocus()
  },
}

// ── Dark ─────────────────────────────────────────────────────────────────────

export const Dark: Story = {
  globals: { theme: 'dark' },
  args: {
    loadHistory: history(
      turn(1, 'What does a shield spell stop?', 'It stops the triggering attack, and magic missile outright.'),
    ),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await expect(await canvas.findByText('What does a shield spell stop?')).toBeInTheDocument()
  },
}

export const DarkEmpty: Story = {
  globals: { theme: 'dark' },
}

export const DarkAnswerFailed: Story = {
  globals: { theme: 'dark' },
  args: { post: answers({ kind: 'error', message: 'Network unreachable.' }) },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    const field = await canvas.findByRole('textbox')
    field.focus()
    await userEvent.keyboard('Anything?{Enter}')
    await expect(await canvas.findByText('Network unreachable.')).toBeInTheDocument()
  },
}

/**
 * agent-forge-harness-0rn: "Jump to latest" was 36px tall, under the 44px
 * floor at every width. Measured here on a phone, where it is tapped.
 */
export const ScrolledAwayFromLatestPhone390: Story = {
  ...ScrolledAwayFromLatest,
  ...atViewport('phone390'),
  play: async ({ canvasElement }) => {
    await expectViewport('phone390')
    const canvas = within(canvasElement)
    await canvas.findByText(/Answer 10\./)
    const feed = canvasElement.querySelector('.chat-pane__exchanges')
    if (feed instanceof HTMLElement) {
      feed.scrollTop = 0
      feed.dispatchEvent(new Event('scroll'))
    }
    const jump = await canvas.findByRole('button', { name: /jump to latest/i })
    await expect(jump.getBoundingClientRect().height).toBeGreaterThanOrEqual(44)
  },
}
