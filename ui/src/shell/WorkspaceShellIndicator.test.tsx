/**
 * WorkspaceShell with the reveal indicator (agent-forge-harness-1kg.7.3 PR-2, REVEAL-14): the
 * REAL providers and the real shell. What is proven here is what the shell does around the
 * indicator: it is in the header row of every channel and every layout, it stays operable above
 * a modal (the sheet, the nav drawer), another document's sheet opens from it without swapping
 * the canvas, and it can never strand the shell inert or lose focus to <body>.
 */

import * as React from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '../ds/theme'
import { BRANN, FIXTURE_SESSION_ID, liveFixture, pictureFixture } from '../gm/revealFixtures'
import { installMatchMediaWidth, type MatchMediaWidthStub } from '../testing/matchMediaWidth'
import {
  defaultWorkbenchRoute, documentBody, live, mountSelected, mountWorkbench, revealPicture, seatBody, tableSessionBody, versionBody,
  type Call, type MountOptions, type Route,
} from '../testing/workbenchHarness'
import { ConversationStoreProvider } from './ConversationStoreContext'
import { MemoryConversationStore } from './conversationStore'
import { WorkspaceShell } from './WorkspaceShell'

let widthStub: MatchMediaWidthStub | null = null

afterEach(() => {
  widthStub?.restore()
  widthStub = null
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
})

const WITH_DOC: MountOptions = {
  hash: '#campaign=cmp_A&document=doc_a',
  restore: { campaignId: 'cmp_A', conversationId: null, documentId: 'doc_a' },
}

const isReveals = (call: Call): boolean => call.method === 'GET' && /\/reveals$/.test(call.url)
const isStop = (call: Call): boolean => call.method === 'POST' && /\/reveals\/stop$/.test(call.url)

const ONE = revealPicture({ epoch: 3, table: liveFixture('doc_a', ['name', 'voice']) })
const TWO = revealPicture({
  epoch: 3,
  table: liveFixture('doc_a', ['name', 'voice']),
  participants: { [BRANN.participant_id]: liveFixture('doc_b', ['name'], { version: 4 }) },
})

function routeFor(picture: unknown): Route {
  let stopped = false
  return (call) => {
    if (isReveals(call)) return { status: 200, body: stopped ? revealPicture({ epoch: 4 }) : picture }
    if (isStop(call)) {
      stopped = true
      return { status: 200, body: revealPicture({ epoch: 4 }) }
    }
    if (call.method === 'GET' && /\/participants/.test(call.url)) return { status: 200, body: seatBody([BRANN]) }
    if (call.method === 'POST' && /\/seal$/.test(call.url)) {
      const id = /documents\/(doc_\w+)\/seal/.exec(call.url)?.[1] ?? 'doc_a'
      return { status: 200, body: documentBody('cmp_A', id, { version: versionBody(7) }) }
    }
    if (call.method === 'GET' && /\/versions\/\d+$/.test(call.url)) {
      return { status: 200, body: { schema_version: 1, document_id: 'doc_b', type: 'npc', type_version: 1, version: versionBody(4), data: { name: 'Brannoch', voice: 'Gruff' } } }
    }
    return defaultWorkbenchRoute(call)
  }
}

async function mountShell(width: number, picture: unknown, options: MountOptions = {}) {
  widthStub = installMatchMediaWidth(width)
  const store = new MemoryConversationStore()
  const wrap = (children: React.ReactNode): React.JSX.Element => (
    <ThemeProvider initialTheme="light">
      <ConversationStoreProvider store={store}>{children}</ConversationStoreProvider>
    </ThemeProvider>
  )
  return mountSelected(() => <WorkspaceShell />, { stubGlobalFetch: true, wrap, route: routeFor(picture), ...options })
}

const indicator = (): HTMLElement => screen.getByRole('group', { name: 'What the table sees' })
const parts = (): Element[] => [...document.querySelectorAll('.workspace-shell__chrome-part, .app-header__controls')]

describe('in the header row of every channel and every layout (REVEAL-14)', () => {
  it.each(['sage', 'spell', 'rules', 'gm'] as const)('is in the %s channel', async (mode) => {
    await mountShell(1280, ONE, { mode })
    await screen.findByRole('button', { name: 'Stop all (1)' })
    expect(live.nav.mode).toBe(mode)
    expect(document.querySelector('.app-header')).toContainElement(indicator())
  })

  it.each([1280, 900, 375])('is in the header at %ipx', async (width) => {
    await mountShell(width, ONE)
    await screen.findByRole('button', { name: 'Stop all (1)' })
    expect(document.querySelector('.app-header')).toContainElement(indicator())
    expect(within(indicator()).getByRole('button', { name: /Revealed/ })).toBeVisible()
  })

  it('shows nothing when nothing is live, so the header is as it was', async () => {
    await mountShell(1280, revealPicture({ epoch: 3 }))
    await waitFor(() => expect(live.reveals.status).toBe('live'))
    expect(screen.queryByRole('group', { name: 'What the table sees' })).toBeNull()
  })
})

describe('it stays operable above a modal', () => {
  it('is not inert while the reveal sheet is, and Stop all works through the open sheet', async () => {
    const user = userEvent.setup()
    const { server } = await mountShell(1280, ONE, WITH_DOC)
    await user.click(await screen.findByRole('button', { name: 'Change what the table sees' }))
    const sheet = await screen.findByRole('dialog', { name: 'Reveal Ondrey' })
    expect(parts().length).toBeGreaterThan(0)
    for (const part of parts()) expect(part).toHaveAttribute('inert')
    expect(document.querySelector('.workspace-shell__body')).toHaveAttribute('inert')
    // Positive control above; the point of this test:
    expect(indicator().closest('[inert]')).toBeNull()
    const stop = within(indicator()).getByRole('button', { name: 'Stop all (1)' })
    stop.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(server.calls.filter(isStop)).toHaveLength(1))
    expect(JSON.parse(server.calls.find(isStop)?.body ?? '{}')).toMatchObject({ scope: 'all' })
    await waitFor(() => expect(stop).not.toBeInTheDocument())
    expect(sheet.contains(document.activeElement)).toBe(true)
  })

  it('is not inert while the navigation drawer is open on a phone', async () => {
    const user = userEvent.setup()
    await mountShell(375, ONE)
    await screen.findByRole('button', { name: 'Stop all (1)' })
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const drawer = await screen.findByRole('dialog', { name: 'Navigation' })
    for (const part of parts()) expect(part).toHaveAttribute('inert')
    expect(indicator().closest('[inert]')).toBeNull()
    const stop = within(indicator()).getByRole('button', { name: 'Stop all (1)' })
    expect(stop).toBeEnabled()
    stop.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(stop).not.toBeInTheDocument())
    expect(drawer.contains(document.activeElement)).toBe(true)
  })

  it('is not inert behind the loss guard either', async () => {
    const user = userEvent.setup()
    await mountShell(1280, ONE, WITH_DOC)
    await screen.findByRole('button', { name: 'Stop all (1)' })
    await screen.findByRole('heading', { name: 'Ondrey' })
    act(() => {
      live.actions.registerDirtySource({ isDirty: () => true, flush: () => Promise.resolve('failed'), discard: () => undefined })
    })
    await user.click(screen.getByRole('button', { name: 'Close canvas' }))
    await screen.findByRole('dialog', { name: 'You have unsaved changes to Ondrey' })
    for (const part of parts()) expect(part).toHaveAttribute('inert')
    expect(indicator().closest('[inert]')).toBeNull()
  })
})

describe('a thread image keeps the workspace Stop and owns keyboard focus', () => {
  const when = '2026-09-16T19:35:00Z'
  const liveHeader = () => screen.getByRole('group', { name: 'Live at the table' })
  async function openImage(width: number, stop: Route, readUnavailable = false) {
    const picture = revealPicture({ epoch: 3, table: liveFixture('doc_a', ['name'], { stale_text: true }) })
    const normal = routeFor(picture)
    const mounted = await mountShell(width, picture, {
      hash: '#campaign=cmp_A&conversation=cnv_map',
      restore: { campaignId: 'cmp_A', conversationId: 'cnv_map' },
      route: (call) => {
        if (isStop(call)) return stop(call)
        if (readUnavailable && isReveals(call)) return { status: 503 }
        if (call.url === '/conversations/cnv_map') return { status: 200, body: {
          schema_version: 1, conversation_id: 'cnv_map', campaign_id: 'cmp_A', started_mode: 'gm',
          title: null, created_at: when, updated_at: null, archived_at: null,
        } }
        if (call.url === '/conversations/cnv_map/timeline') return { status: 200, body: {
          schema_version: 1, conversation_id: 'cnv_map', next_cursor: null, items: [{
            schema_version: 1, entry_kind: 'attached_image', entry_id: 'ent_map', created_at: when, use: 'map', asset_id: 'ast_map',
          }],
        } }
        if (call.url.endsWith('/assets/ast_map/status')) return { status: 200, body: {
          schema_version: 1, campaign_id: 'cmp_A', asset_id: 'ast_map', kind: 'image', state: 'ready', media_type: 'image/png',
          size_bytes: 4, width: 80, height: 40, alt: 'Ferry map', duration_ms: null, failure: null, created_at: when, updated_at: when,
        } }
        return normal(call)
      },
    })
    const user = userEvent.setup()
    const opener = await screen.findByRole('button', { name: 'Expand image' })
    await user.click(opener)
    const image = await screen.findByRole('dialog', { name: 'Map' })
    return { ...mounted, user, opener, image }
  }

  it.each([375, 1280])('keeps the header Stop reachable without opening a second sheet at %ipx', async width => {
    const { image, user, server } = await openImage(width, () => 'defer')
    expect(document.querySelector('.workspace-shell__body')).toHaveAttribute('inert')
    expect(liveHeader().closest('[inert]')).toBeNull()
    const header = within(liveHeader())
    expect(header.queryByRole('button', { name: 'Update…' })).toBeNull()
    await user.click(header.getByRole('button', { name: '1 live' }))
    const list = within(header.getByRole('list'))
    expect(list.getByText(/Ondrey/)).toBeVisible()
    expect(list.queryByRole('button', { name: /^Ondrey/ })).toBeNull()
    expect(list.getByRole('button', { name: 'Stop showing Ondrey' })).toBeEnabled()
    const stop = header.getByRole('button', { name: 'Stop all' })
    await user.click(stop)
    expect(image.contains(document.activeElement)).toBe(true)
    expect(stop).toBeEnabled()
    expect(header.getAllByText('Stopping…').length).toBeGreaterThan(0)
    const pending = server.calls.filter(isStop)
    expect(pending).toHaveLength(1)
    await act(async () => pending[0].reply({ status: 200, body: revealPicture({ epoch: 4 }) }))
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Live at the table' })).toBeNull())
    expect(image.contains(document.activeElement)).toBe(true)
    expect(document.querySelector('.workspace-shell__body')).toHaveAttribute('inert')
  })

  it('keeps the image keyboard session after a refused Stop', async () => {
    const { image, user, opener } = await openImage(375, () => ({ status: 503 }))
    await user.click(within(liveHeader()).getByRole('button', { name: 'Stop all' }))
    expect(await within(liveHeader()).findByText("Couldn't stop showing — retrying")).toBeVisible()
    expect(image.contains(document.activeElement)).toBe(true)
    await user.keyboard('{Escape}')
    await waitFor(() => expect(opener).toHaveFocus())
    expect(document.querySelector('.workspace-shell__body')).not.toHaveAttribute('inert')
  })

  it('keeps Stop available when the shell cannot read what the table is showing', async () => {
    const { user, server, image } = await openImage(1280, () => 'defer', true)
    expect(within(liveHeader()).getByText('Reconnecting…')).toBeVisible()
    await user.click(within(liveHeader()).getByRole('button', { name: 'Stop all' }))
    expect(server.calls.filter(isStop)).toHaveLength(1)
    expect(image.contains(document.activeElement)).toBe(true)
  })

  it('clears a refused named Stop when Stop all confirms an empty table', async () => {
    const { user, image } = await openImage(375, call => JSON.parse(call.body ?? '{}').scope === 'document'
      ? { status: 422 } : { status: 200, body: revealPicture({ epoch: 4 }) })
    const header = within(liveHeader())
    await user.click(header.getByRole('button', { name: '1 live' }))
    await user.click(header.getByRole('button', { name: 'Stop showing Ondrey' }))
    expect(await header.findByText(/Couldn’t confirm Stop/)).toBeVisible()
    await user.click(header.getByRole('button', { name: 'Stop all' }))
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Live at the table' })).toBeNull())
    expect(image.contains(document.activeElement)).toBe(true)
  })

  it('hands focus to a reveal sheet that finishes opening after the image', async () => {
    const { image, opener } = await openImage(1280, () => 'defer')
    act(() => live.reveals.openSheet('doc_a', null, null))
    await waitFor(() => expect(image).not.toBeInTheDocument())
    // Preparation replaces the initially mounted sheet; check the current surface.
    await waitFor(() => expect(screen.getByRole('dialog', { name: 'Reveal Ondrey' }).contains(document.activeElement)).toBe(true))
    expect(opener).not.toHaveFocus()
    expect(document.querySelector('.workspace-shell__body')).toHaveAttribute('inert')
  })
})

describe("another document's sheet, without swapping the canvas (REVEAL-14)", () => {
  async function openBrannoch(width = 1280) {
    const user = userEvent.setup()
    const mounted = await mountShell(width, TWO, WITH_DOC)
    await screen.findByRole('heading', { name: 'Ondrey' })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    const row = within(within(indicator()).getByRole('list')).getByRole('button', { name: /^Brannoch/ })
    await user.click(row)
    const sheet = await screen.findByRole('dialog', { name: 'Reveal Brannoch' })
    return { ...mounted, user, sheet, row }
  }

  it('opens that document in a dialog while the canvas keeps showing the open one', async () => {
    await openBrannoch()
    expect(live.state.doc.kind === 'open' && live.state.doc.document.document_id).toBe('doc_a')
    expect(screen.getAllByRole('heading', { name: 'Ondrey' }).length).toBeGreaterThan(0)
    for (const part of parts()) expect(part).toHaveAttribute('inert')
    expect(indicator().closest('[inert]')).toBeNull()
  })

  it('Cancel closes it, lifts the inert, and focus lands on the canvas title when the list that opened it is gone', async () => {
    const { user, sheet } = await openBrannoch()
    await user.click(within(sheet).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(parts().some((part) => part.hasAttribute('inert'))).toBe(false)
    expect(document.querySelector('.workspace-shell__body')).not.toHaveAttribute('inert')
    expect(live.reveals.sheet).toBeNull()
    await waitFor(() => expect(document.activeElement).not.toBe(document.body))
  })

  it('a fragment edit naming another document ends it: no dialog and nothing left inert', async () => {
    await openBrannoch()
    await act(async () => {
      window.location.hash = '#campaign=cmp_A&document=doc_c'
      window.dispatchEvent(new HashChangeEvent('hashchange'))
    })
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Reveal Brannoch' })).toBeNull())
    expect(live.reveals.sheet).toBeNull()
    expect(parts().some((part) => part.hasAttribute('inert'))).toBe(false)
    expect(document.querySelector('.workspace-shell__body')).not.toHaveAttribute('inert')
  })

  it('works on a phone: a full-screen sheet with the indicator still reachable above it', async () => {
    const { sheet } = await openBrannoch(375)
    expect(sheet).toHaveAttribute('aria-modal', 'true')
    expect(indicator().closest('[inert]')).toBeNull()
  })
})

describe('focus never falls to <body> when the indicator goes away', () => {
  const selectedChannel = () => within(screen.getByRole('navigation', { name: 'Channels' })).getByRole('button', { pressed: true })

  async function splitControlsWithPendingRead(domain: 'reveal' | 'audio' = 'reveal') {
    let sounding = true
    let showReveal = true
    let holdRead = false
    let held: Call | undefined
    const empty = pictureFixture({ epoch: 4 })
    empty.slots[0].seq = 2
    const revealAnswer = () => showReveal ? ONE : { schema_version: 1, state: empty }
    const frames = () => ['ambience', 'one_shot'].map(slot => ({
      schema_version: 1, event: 'audio', slot, session_id: FIXTURE_SESSION_ID, gen: 1,
      audio_epoch: sounding ? 0 : 1, seq: slot === 'one_shot' ? 0 : sounding ? 1 : 2,
      playing: slot === 'ambience' && sounding ? { cue_id: 'cue_Rain', title: 'Rain', loop: true,
        start_offset_ms: 0, duration_ms: 20000, started_at: '2026-11-27T19:00:00Z' } : null,
    }))
    const { server } = await mountShell(1280, ONE, { route: call => {
      if (call.url.endsWith('/table-session')) return { status: 200, body: tableSessionBody({ audio: true }) }
      if (call.url.endsWith('/cues/capability')) return { status: 204 }
      const domainRead = domain === 'reveal' ? isReveals(call) : call.method === 'GET' && call.url.endsWith('/audio')
      if (domainRead && holdRead) { held = call; return 'defer' }
      if (isStop(call)) { showReveal = false; return { status: 200, body: revealAnswer() } }
      if (isReveals(call)) return { status: 200, body: revealAnswer() }
      if (call.method === 'POST' && call.url.endsWith('/audio/stop')) sounding = false
      if (call.url.endsWith('/audio') || call.url.endsWith('/audio/stop')) return { status: 200, body: frames() }
      return defaultWorkbenchRoute(call)
    } })
    const audio = within(await screen.findByRole('region', { name: 'Live table audio' }))
    await audio.findByRole('button', { name: 'Stop Rain' })
    const audioStop = audio.getByRole('button', { name: 'Stop all' })
    const revealStop = within(indicator()).getByRole('button', { name: 'Stop all (1)' })
    holdRead = true
    const pending = domain === 'reveal' ? live.reveals.refresh() : undefined
    // Cue playback polls independently of the reveal store's explicit refresh.
    await waitFor(() => expect(held).toBeDefined(), { timeout: 4000 })
    async function finishRead() {
      holdRead = false
      if (domain === 'reveal') showReveal = false
      else sounding = false
      await act(async () => {
        held!.reply({ status: 200, body: domain === 'reveal' ? revealAnswer() : frames() })
        await pending
      })
      expect(domain === 'reveal' ? revealStop : audioStop).not.toBeInTheDocument()
    }
    return { audioStop, revealStop, finishRead, server }
  }

  it('moves a focused reveal Stop to the surviving audio Stop when a read withdraws the reveal', async () => {
    const { audioStop, revealStop, finishRead, server } = await splitControlsWithPendingRead()
    revealStop.focus()
    await finishRead()
    expect(audioStop).toHaveFocus()
    expect(server.calls.filter(call => call.method === 'POST' && call.url.endsWith('/audio/stop'))).toHaveLength(0)

    await userEvent.setup().keyboard('{Enter}')
    await waitFor(() => expect(audioStop).not.toBeInTheDocument())
    expect(server.calls.filter(call => call.method === 'POST' && call.url.endsWith('/audio/stop'))).toHaveLength(1)
    expect(server.calls.filter(isStop)).toHaveLength(0)
    expect(selectedChannel()).toHaveFocus()
  })

  it('moves a focused audio Stop to the surviving reveal Stop when a read finds silence', async () => {
    const { audioStop, revealStop, finishRead, server } = await splitControlsWithPendingRead('audio')
    const firstCall = server.calls.length
    audioStop.focus()
    await finishRead()
    expect(revealStop).toHaveFocus()
    const posts = () => server.calls.slice(firstCall).filter(call => call.method === 'POST')
    expect(posts()).toHaveLength(0)

    await userEvent.setup().keyboard('{Enter}')
    await waitFor(() => expect(revealStop).not.toBeInTheDocument())
    expect(posts().map(call => call.url)).toEqual(['/campaigns/cmp_A/reveals/stop'])
    expect(JSON.parse(posts()[0].body!)).toMatchObject({ scope: 'all' })
    expect(selectedChannel()).toHaveFocus()
  })

  it.each(['blur', 'outside', 'summary'] as const)('preserves the %s focus choice when the reveal read settles', async choice => {
    const { audioStop, revealStop, finishRead } = await splitControlsWithPendingRead()
    revealStop.focus()
    const outside = screen.getByRole('switch', { name: 'Dark theme' })
    if (choice === 'blur') revealStop.blur()
    if (choice === 'outside') outside.focus()
    if (choice === 'summary') within(indicator()).getByRole('button', { name: /^Revealed/ }).focus()
    await finishRead()
    expect(audioStop).not.toHaveFocus()
    const expected = choice === 'blur' ? document.body
      : choice === 'outside' ? outside : selectedChannel()
    expect(expected).toHaveFocus()
  })

  it('pressing the last Stop moves focus to the selected channel', async () => {
    const user = userEvent.setup()
    await mountShell(1280, ONE)
    const stop = await screen.findByRole('button', { name: 'Stop all (1)' })
    stop.focus()
    await user.click(stop)
    await waitFor(() => expect(screen.queryByRole('group', { name: 'What the table sees' })).toBeNull())
    const channels = screen.getByRole('navigation', { name: 'Channels' })
    expect(within(channels).getByRole('button', { name: 'GM' })).toHaveFocus()
  })
})

describe('a peer removes a named reveal while another stays live', () => {
  async function mountPeerRead({ openDrawer = false } = {}) {
    let picture = TWO
    const normal = routeFor(TWO)
    const { server } = await mountShell(openDrawer ? 375 : 1280, TWO, {
      route: call => isReveals(call) ? { status: 200, body: picture } : normal(call),
    })
    const user = userEvent.setup()
    if (openDrawer) await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const toggle = await screen.findByRole('button', { name: /^Revealed · Ondrey/ })
    await user.click(toggle)
    const named = await screen.findByRole('button', { name: 'Stop showing Brannoch' })
    named.focus()
    const withdraw = async () => {
      const state = pictureFixture({ epoch: 4, table: liveFixture('doc_a', ['name', 'voice']),
        participants: { [BRANN.participant_id]: null } })
      state.slots[1].seq++
      picture = { schema_version: 1, state }
      await act(() => live.reveals.refresh())
      expect(named).not.toBeInTheDocument()
    }
    return { named, toggle, user, server, withdraw }
  }

  it('returns to the list toggle and Enter closes the list without stopping anything', async () => {
    const { toggle, withdraw, user, server } = await mountPeerRead()
    await withdraw()
    expect(toggle).toHaveFocus()
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await user.keyboard('{Enter}')
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(server.calls.filter(isStop)).toHaveLength(0)
  })

  it.each(['named row', 'surviving summary'])('keeps focus safe when a reconnect removes the %s', async source => {
    const { toggle, withdraw, user, server } = await mountPeerRead()
    if (source === 'surviving summary') {
      await withdraw()
      expect(toggle).toHaveFocus()
    }
    const sink = live.revealSink!
    await act(async () => { sink.begin().unknown() })
    expect(indicator()).toHaveAttribute('data-state', 'unknown')
    expect(indicator()).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(server.calls.filter(isStop)).toHaveLength(0)
    await act(async () => { sink.begin().apply(null) })
    const channels = within(screen.getByRole('navigation', { name: 'Channels' }))
    expect(channels.getByRole('button', { name: 'GM', pressed: true })).toHaveFocus()
  })

  it.each(['blur', 'outside', 'surviving row'] as const)('preserves the deliberate %s', async choice => {
    const { named, withdraw } = await mountPeerRead()
    const target = choice === 'outside' ? screen.getByRole('switch', { name: 'Dark theme' })
      : choice === 'surviving row' ? screen.getByRole('button', { name: 'Stop showing Ondrey' }) : document.body
    if (choice === 'blur') named.blur()
    else target.focus()
    await withdraw()
    expect(target).toHaveFocus()
  })

  it('returns the keyboard to an open drawer after its overlaid named action disappears', async () => {
    const { withdraw, user, server } = await mountPeerRead({ openDrawer: true })
    const drawer = screen.getByRole('dialog', { name: 'Navigation' })
    await withdraw()
    expect(drawer).toHaveFocus()
    await user.tab()
    expect(drawer).toContainElement(document.activeElement as HTMLElement)
    expect(server.calls.filter(isStop)).toHaveLength(0)
  })
})

const statusText = (): string =>
  [...document.querySelectorAll('[role="status"], [aria-live], [role="alert"]')].map((node) => node.textContent ?? '').join(' ')

describe('every outcome is spoken in every channel, not only the GM channel (REVEAL-14, A-29)', () => {
  const unreachable = (picture: unknown): Route => (call) =>
    isStop(call) ? { status: 503, body: {} } : routeFor(picture)(call)

  it.each(['sage', 'spell', 'rules'] as const)('%s: Stop all reaches a status node', async (mode) => {
    const user = userEvent.setup()
    await mountShell(1280, ONE, { mode })
    await user.click(await screen.findByRole('button', { name: 'Stop all (1)' }))
    await waitFor(() => expect(statusText()).toContain('Stopped showing everything'))
  })

  it.each(['sage', 'spell', 'rules'] as const)('%s: a row Stop reaches a status node', async (mode) => {
    const user = userEvent.setup()
    await mountShell(1280, TWO, { mode })
    await waitFor(() => expect(live.reveals.titles.size).toBe(2))
    await user.click(within(indicator()).getByRole('button', { name: /^Revealed/ }))
    await user.click(within(indicator()).getByRole('button', { name: 'Stop showing Brannoch' }))
    await waitFor(() => expect(statusText()).toContain('Stopped showing Brannoch'))
  })

  it.each(['sage', 'spell', 'rules'] as const)('%s: a Stop that cannot reach the server reaches a status node', async (mode) => {
    const user = userEvent.setup()
    await mountShell(1280, ONE, { mode, route: unreachable(ONE) })
    await user.click(await screen.findByRole('button', { name: 'Stop all (1)' }))
    await waitFor(() => expect(statusText()).toContain("Couldn't stop showing — retrying"))
  })

  it('a player has no reveal announcer', async () => {
    widthStub = installMatchMediaWidth(1280)
    const wrap = (children: React.ReactNode): React.JSX.Element => (
      <ThemeProvider initialTheme="light">
        <ConversationStoreProvider store={new MemoryConversationStore()}>{children}</ConversationStoreProvider>
      </ThemeProvider>
    )
    await mountWorkbench(() => <WorkspaceShell />, { role: 'player', hash: '#campaign=cmp_A', stubGlobalFetch: true, mode: 'sage', wrap })
    await waitFor(() => expect(live.reveals.status).toBe('idle'))
    expect(document.querySelector('[data-reveal-announcer]')).toBeNull()
  })
})

describe('a player never sees it', () => {
  it('renders no indicator and makes no reveal request for a player account', async () => {
    widthStub = installMatchMediaWidth(1280)
    const wrap = (children: React.ReactNode): React.JSX.Element => (
      <ThemeProvider initialTheme="light">
        <ConversationStoreProvider store={new MemoryConversationStore()}>{children}</ConversationStoreProvider>
      </ThemeProvider>
    )
    const { server } = await mountWorkbench(() => <WorkspaceShell />, {
      role: 'player', hash: '#campaign=cmp_A', stubGlobalFetch: true, mode: 'sage', wrap,
    })
    await waitFor(() => expect(live.reveals.status).toBe('idle'))
    expect(screen.queryByRole('group', { name: 'What the table sees' })).toBeNull()
    expect(server.calls.filter((call) => call.url.includes('/reveals'))).toEqual([])
  })
})
