/**
 * RevealIndicator.test.tsx -- the workspace indicator (agent-forge-harness-1kg.7.3 PR-2, REVEAL-14,
 * REVEAL-13, REVEAL-16, REVEAL-8). It reads the same store the canvas does, so the two agree by
 * construction. Real providers over the recording server.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BRANN, FIXTURE_SESSION_ID, liveFixture, pictureFixture } from '../gm/revealFixtures'
import {
  defaultWorkbenchRoute, flush, live, mountSelected, mountWorkbench, revealPicture, run, seatBody,
  type Call, type Route,
} from '../testing/workbenchHarness'
import { RevealIndicator } from './RevealIndicator'
import * as cuePlayback from './cuePlayback'

const DOC = 'doc_a'
const OTHER = 'doc_b'

const isRevealGet = (call: Call): boolean => call.method === 'GET' && /\/reveals$/.test(call.url)
const isStopPost = (call: Call): boolean => call.method === 'POST' && /\/reveals\/stop$/.test(call.url)
const stops = (server: { calls: Call[] }): Array<Record<string, unknown>> =>
  server.calls.filter(isStopPost).map((call) => JSON.parse(call.body ?? '{}') as Record<string, unknown>)

const one = revealPicture({ epoch: 3, table: liveFixture(DOC, ['name', 'voice']) })
const two = revealPicture({
  epoch: 3,
  table: liveFixture(DOC, ['name', 'voice']),
  participants: { [BRANN.participant_id]: liveFixture(OTHER, ['name']) },
})

const withPicture = (picture: unknown, stop: { status: number; body?: unknown } = { status: 200, body: revealPicture({ epoch: 4 }) }): Route =>
  (call) => {
    if (isRevealGet(call)) return { status: 200, body: picture }
    if (isStopPost(call)) return stop
    if (call.method === 'GET' && /\/participants/.test(call.url)) return { status: 200, body: seatBody([BRANN]) }
    return defaultWorkbenchRoute(call)
  }

const indicator = (): HTMLElement => screen.getByRole('group', { name: 'What the table sees' })

function namedItems() {
  const items = new Set<HTMLElement>()
  const ref = (node: HTMLElement | null) => {
    if (node) {
      items.add(node)
      return () => { items.delete(node) }
    }
  }
  return { items, ref }
}

afterEach(() => {
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
})

describe('when it is shown', () => {
  it.each([
    ['nothing is live', revealPicture({ epoch: 3 })],
    ['there is no live session', revealPicture(null)],
  ])('renders nothing when %s, and renders once something is', async (_name, picture) => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(picture) })
    await waitFor(() => expect(['live', 'none']).toContain(live.reveals.status))
    expect(screen.queryByRole('group', { name: 'What the table sees' })).toBeNull()
  })

  it('renders nothing for a player account, which makes no reveal request', async () => {
    const { server } = await mountWorkbench(() => <RevealIndicator />, { role: 'player', hash: '#campaign=cmp_A' })
    await flush()
    expect(screen.queryByRole('group', { name: 'What the table sees' })).toBeNull()
    expect(server.calls.filter((call) => /\/reveals/.test(call.url))).toEqual([])
  })

  it('renders nothing while the first picture loads: it never reads as nothing revealed or as unknown', async () => {
    const route: Route = (call) => (isRevealGet(call) ? 'defer' : defaultWorkbenchRoute(call))
    await mountSelected(() => <RevealIndicator />, { route })
    await flush()
    expect(live.reveals.status).toBe('loading')
    expect(screen.queryByRole('group')).toBeNull()
  })

  it('REVEAL-13: an unreadable picture reads unknown, with Stop all and no list, never "nothing revealed"', async () => {
    const route: Route = (call) => (isRevealGet(call) ? { status: 503, body: {} } : defaultWorkbenchRoute(call))
    const { server } = await mountSelected(() => <RevealIndicator />, { route })
    await waitFor(() => expect(live.reveals.status).toBe('unknown'))
    const group = indicator()
    expect(group).toHaveAttribute('tabindex', '-1')
    expect(within(group).getByText('Reveal state unknown — reconnecting')).toBeInTheDocument()
    expect(within(group).queryByRole('button', { name: /^Revealed/ })).toBeNull()
    await userEvent.setup().click(within(group).getByRole('button', { name: 'Stop all' }))
    await waitFor(() => expect(stops(server)).toHaveLength(1))
    expect(stops(server)[0]).toMatchObject({ scope: 'all' })
  })
})

describe('the summary (REVEAL-14)', () => {
  it('observes the focused summary leaving when a live picture becomes unknown', async () => {
    let unavailable = false
    const detach = vi.fn()
    const observe = (node: HTMLElement | null) => {
      if (node) return () => { detach(node, node.ownerDocument.activeElement) }
    }
    await mountSelected(() => <RevealIndicator namedItemRef={observe} />, {
      route: call => unavailable && isRevealGet(call) ? { status: 503 } : withPicture(one)(call),
    })
    const toggle = await screen.findByRole('button', { name: /^Revealed/ })
    const group = indicator()
    const user = userEvent.setup()
    await user.click(toggle)
    await user.keyboard('{Escape}')
    expect(toggle).toHaveFocus()
    expect(detach).not.toHaveBeenCalledWith(toggle, expect.anything())

    unavailable = true
    await run(() => live.reveals.refresh())
    expect(toggle).not.toBeInTheDocument()
    expect(detach).toHaveBeenCalledWith(toggle, toggle)
    expect(indicator()).toBe(group)
    expect(within(group).getByText('Reveal state unknown — reconnecting')).toBeVisible()
  })

  it('names the first live document by title and who sees it', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(one) })
    await waitFor(() => expect(live.reveals.titles.get(DOC)).toBe('Ondrey'))
    expect(within(indicator()).getByRole('button', { name: 'Revealed · Ondrey (table)' })).toBeInTheDocument()
  })

  it('counts the others, and names a private audience once the seats are known', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    expect(within(indicator()).getByRole('button', { name: 'Revealed · Ondrey (table) · +1 more' })).toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    const list = within(indicator()).getByRole('list', { name: 'Everything the table is shown' })
    await waitFor(() => expect(within(list).getByText('Brannoch (Brann)')).toBeInTheDocument())
    expect(within(list).getByText('Ondrey (table)')).toBeInTheDocument()
  })
})

it('replaces a compact cue row when another cue of the same name occupies its slot', async () => {
  const playback = new cuePlayback.CuePlayback('cmp_A', FIXTURE_SESSION_ID)
  const stop = vi.spyOn(playback, 'stop').mockResolvedValue()
  const audio = vi.spyOn(cuePlayback, 'useCuePlayback')
  const setCue = (id: string, seq: number) => audio.mockReturnValue({ ...playback.snapshot(), playback, connected: true,
    frames: [{ schema_version: 1, event: 'audio', slot: 'ambience', session_id: FIXTURE_SESSION_ID, gen: 1,
      audio_epoch: 1, seq, playing: { cue_id: id, title: 'Rain', loop: true, start_offset_ms: 0,
        duration_ms: 20000, started_at: '2026-11-27T19:00:00Z' } }],
  })
  setCue('cue_old', 1)
  const { items, ref } = namedItems()
  const table = liveFixture(DOC, ['name', 'voice'])
  await mountSelected(() => <RevealIndicator compactLive namedItemRef={ref} />, { route: withPicture(revealPicture({ table })) })
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '2 live' }))
  const original = screen.getByRole('button', { name: 'Stop Rain' })
  const originalRow = original.closest('li')!
  const reveal = await screen.findByRole('button', { name: 'Stop showing Ondrey' })
  expect(items.has(originalRow)).toBe(true)
  expect(items.has(reveal.closest('li')!)).toBe(true)

  original.focus()
  setCue('cue_new', 2)
  act(() => live.revealSink!.begin().apply(pictureFixture({ epoch: 4, table })))
  const replacement = screen.getByRole('button', { name: 'Stop Rain' })
  expect(original).not.toBeInTheDocument()
  expect(replacement).not.toHaveFocus()
  expect(items.has(originalRow)).toBe(false)
  expect(items.has(replacement.closest('li')!)).toBe(true)
  expect(reveal).toBeInTheDocument()
  expect(stop).not.toHaveBeenCalled()
  await user.click(replacement)
  expect(stop).toHaveBeenCalledExactlyOnceWith('cue_new')
})

describe('Stop (X-3): always separate, never confirmed by a dialog', () => {
  it('Stop all (n) counts what is live and sends scope all at once', async () => {
    const { server } = await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    await userEvent.setup().click(within(indicator()).getByRole('button', { name: 'Stop all (2)' }))
    await waitFor(() => expect(stops(server)).toHaveLength(1))
    expect(stops(server)[0]).toMatchObject({ scope: 'all' })
    expect(stops(server)[0]).not.toHaveProperty('document_id')
    expect(screen.queryByRole('dialog')).toBeNull()
    await waitFor(() => expect(live.reveals.announcement).toBe('Stopped showing everything'))
  })

  it('a row has its own Stop, naming the document and sending only that document', async () => {
    const { server } = await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    await user.click(within(indicator()).getByRole('button', { name: 'Stop showing Brannoch' }))
    await waitFor(() => expect(stops(server)).toHaveLength(1))
    expect(stops(server)[0]).toMatchObject({ scope: 'document', document_id: OTHER })
    expect(live.reveals.sheet).toBeNull()
  })

  it('a row Stop keeps focus on the list toggle, since the pressed row goes when the Stop lands', async () => {
    const afterStop = revealPicture({ epoch: 4, table: liveFixture(DOC, ['name', 'voice']) })
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two, { status: 200, body: afterStop }) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    const toggle = within(indicator()).getByRole('button', { name: /^Revealed/ })
    await user.click(toggle)
    const stop = within(indicator()).getByRole('button', { name: 'Stop showing Brannoch' })
    stop.focus()
    await user.click(stop)
    await waitFor(() => expect(live.reveals.announcement).toBe('Stopped showing Brannoch'))
    expect(toggle).toHaveFocus()
  })

  it("REVEAL-16: a Stop that cannot reach the server says it is retrying, and the table may still see it", async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(one, { status: 503, body: {} }) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(1))
    await userEvent.setup().click(within(indicator()).getByRole('button', { name: 'Stop all (1)' }))
    expect(await within(indicator()).findByText("Couldn't stop showing — retrying")).toBeInTheDocument()
    // The control stays: a second press sends now.
    expect(within(indicator()).getByRole('button', { name: 'Stop all (1)' })).toBeEnabled()
  })
})

describe('in the GM channel a listed projection opens its sheet', () => {
  it("opens that document's sheet, remembering the control for focus and the canvas document it was opened over", async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    const row = within(within(indicator()).getByRole('list')).getByRole('button', { name: /^Brannoch/ })
    await user.click(row)
    expect(live.reveals.sheet).toEqual({ documentId: OTHER })
    expect(live.reveals.openerRef.current).toBe(row)
    // No canvas document is open here, so the sheet is tied to "none".
    expect(live.reveals.sheetFrom).toBeNull()
  })

  it('with a canvas document open, the sheet is tied to it', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await run(() => live.actions.openDocument({ documentId: DOC, title: null }, { gesture: true }))
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    await user.click(within(within(indicator()).getByRole('list')).getByRole('button', { name: /^Brannoch/ }))
    expect(live.reveals.sheetFrom).toBe(DOC)
  })

  it('closes the list when a projection is chosen', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    const toggle = within(indicator()).getByRole('button', { name: /^Revealed/ })
    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await user.click(within(within(indicator()).getByRole('list')).getByRole('button', { name: /^Brannoch/ }))
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(within(indicator()).queryByRole('list')).toBeNull()
  })

  it('Escape closes the list, returns focus to its toggle, and is handled here so the shell drawer never acts', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    const toggle = within(indicator()).getByRole('button', { name: /^Revealed/ })
    await user.click(toggle)
    within(within(indicator()).getByRole('list')).getAllByRole('button')[0].focus()
    const press = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
    act(() => {
      document.activeElement?.dispatchEvent(press)
    })
    expect(press.defaultPrevented).toBe(true)
    expect(within(indicator()).queryByRole('list')).toBeNull()
    expect(toggle).toHaveFocus()
  })
})

describe('outside the GM channel it is Stop-only (X-9, AE-82)', () => {
  it('a listed projection takes the GM back to the GM channel and opens no sheet', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(two), mode: 'sage' })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    expect(live.nav.mode).toBe('sage')
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    await user.click(within(within(indicator()).getByRole('list')).getByRole('button', { name: /^Go to the GM channel for Brannoch/ }))
    expect(live.nav.mode).toBe('gm')
    expect(live.reveals.sheet).toBeNull()
  })

  it('still stops, all at once and one at a time', async () => {
    const { server } = await mountSelected(() => <RevealIndicator />, { route: withPicture(two), mode: 'rules' })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: 'Stop all (2)' }))
    await waitFor(() => expect(stops(server)).toHaveLength(1))
    expect(stops(server)[0]).toMatchObject({ scope: 'all' })
  })

  it('offers no Update… even for a stale copy: no reveal can be widened from outside the GM channel', async () => {
    const stale = revealPicture({ epoch: 3, table: liveFixture(DOC, ['name'], { stale_text: true }) })
    await mountSelected(() => <RevealIndicator />, { route: withPicture(stale), mode: 'spell' })
    await waitFor(() => expect(live.reveals.titles.size).toBe(1))
    expect(within(indicator()).getByText('Table is seeing an earlier version')).toBeInTheDocument()
    expect(within(indicator()).queryByRole('button', { name: 'Update…' })).toBeNull()
  })
})

describe('REVEAL-8: an earlier version', () => {
  const stale = revealPicture({ epoch: 3, table: liveFixture(DOC, ['name'], { stale_text: true }) })

  it('says the table is seeing an earlier version and offers Update…, which opens that document\'s sheet', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(stale) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(1))
    expect(within(indicator()).getByText('Table is seeing an earlier version')).toBeInTheDocument()
    await userEvent.setup().click(within(indicator()).getByRole('button', { name: 'Update…' }))
    expect(live.reveals.sheet).toEqual({ documentId: DOC })
  })

  it('says nothing when no copy is behind', async () => {
    await mountSelected(() => <RevealIndicator />, { route: withPicture(one) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(1))
    expect(within(indicator()).queryByText('Table is seeing an earlier version')).toBeNull()
    expect(within(indicator()).queryByRole('button', { name: 'Update…' })).toBeNull()
  })

  it('removes the old Update control when a peer changes which document needs updating', async () => {
    const { items, ref } = namedItems()
    const document = liveFixture(DOC, ['name'], { stale_text: true })
    const other = liveFixture(OTHER, ['name'], { stale_text: true })
    const participants = { [BRANN.participant_id]: other }
    await mountSelected(() => <RevealIndicator namedItemRef={ref} />,
      { route: withPicture(revealPicture({ table: document, participants })) })
    const first = await screen.findByRole('button', { name: 'Update…' })
    first.focus()
    expect(items.has(first)).toBe(true)

    act(() => live.revealSink!.begin().apply(pictureFixture({ epoch: 4, table: { ...document, stale_text: false }, participants })))
    const next = screen.getByRole('button', { name: 'Update…' })
    expect(first).not.toBeInTheDocument()
    expect(items.has(first)).toBe(false)
    expect(items.has(next)).toBe(true)
    expect(next).not.toHaveFocus()
    expect(live.reveals.sheet).toBeNull()
    await userEvent.setup().click(next)
    expect(live.reveals.sheet).toEqual({ documentId: OTHER })
  })
})

describe('a held copy is not claimed as seen', () => {
  it('names a waiting document as waiting', async () => {
    const waiting = revealPicture({
      epoch: 3,
      participants: { [BRANN.participant_id]: liveFixture(DOC, ['name'], { pending_delivery: true }) },
    })
    await mountSelected(() => <RevealIndicator />, { route: withPicture(waiting) })
    await waitFor(() => expect(live.reveals.titles.size).toBe(1))
    const user = userEvent.setup()
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    expect(within(indicator()).getByText('Waiting until you confirm the seat')).toBeInTheDocument()
  })
})
