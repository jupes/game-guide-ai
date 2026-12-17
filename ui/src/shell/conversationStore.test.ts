import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render } from '@testing-library/react'
import * as React from 'react'
import { LocalStorageConversationStore, MemoryConversationStore } from './conversationStore'
import {
  ConversationStoreProvider,
  useConversationStore,
} from './ConversationStoreContext'

// ── CP-F5.2 — ConversationStore behaviors (#20) ───────────────────────────────

describe('MemoryConversationStore', () => {
  let store: MemoryConversationStore

  beforeEach(() => {
    store = new MemoryConversationStore()
  })

  it('create returns a conversation with correct id, mode, title, createdAt', () => {
    const conv = store.create('sage')
    expect(conv.id).toBeTruthy()
    expect(typeof conv.id).toBe('string')
    expect(conv.mode).toBe('sage')
    expect(conv.title).toBe('New conversation')
    expect(conv.createdAt).toBeTruthy()
    // createdAt is a valid ISO string
    expect(() => new Date(conv.createdAt)).not.toThrow()
    expect(isNaN(new Date(conv.createdAt).getTime())).toBe(false)
  })

  // ── b8o.2 — per-conversation model preference ─────────────────────────────

  it('create defaults modelPreference to "auto"', () => {
    const conv = store.create('sage')
    expect(conv.modelPreference).toBe('auto')
  })

  it('create accepts an explicit modelPreference', () => {
    const conv = store.create('sage', undefined, 'gpt-4o-mini')
    expect(conv.modelPreference).toBe('gpt-4o-mini')
  })

  it('setModelPreference updates it and notifies', () => {
    const conv = store.create('sage')
    const listener = vi.fn()
    store.subscribe(listener)
    store.setModelPreference(conv.id, 'gpt-4o-mini')
    expect(store.get(conv.id)?.modelPreference).toBe('gpt-4o-mini')
    expect(listener).toHaveBeenCalledTimes(1)
  })

  it('setModelPreference on an unknown id is a silent no-op', () => {
    const listener = vi.fn()
    store.subscribe(listener)
    expect(() => store.setModelPreference('not-a-real-id', 'gpt-4o-mini')).not.toThrow()
    expect(listener).not.toHaveBeenCalled()
  })

  it('setModelPreference does not affect other conversations', () => {
    const a = store.create('sage')
    const b = store.create('sage')
    store.setModelPreference(a.id, 'gpt-4o-mini')
    expect(store.get(b.id)?.modelPreference).toBe('auto')
  })

  // ── rebindPreference (agent-forge-harness-j9w) ──────────────────────────
  // The server's own heal of a retired manual pick — the ONE way
  // boundPreference moves after the first prompt.

  it('rebindPreference moves boundPreference and modelPreference together, and notifies', () => {
    const conv = store.create('sage')
    store.recordFirstPrompt(conv.id, 'What is a basilisk?', 'traveller')
    const listener = vi.fn()
    store.subscribe(listener)

    store.rebindPreference(conv.id, 'adventurer')

    expect(store.get(conv.id)).toMatchObject({
      boundPreference: 'adventurer', modelPreference: 'adventurer',
    })
    expect(listener).toHaveBeenCalledTimes(1)
  })

  it('rebindPreference before the first prompt is a silent no-op', () => {
    // Nothing is bound yet — there is nothing to heal, and doing it anyway
    // would let the picker's own free choice (D6, before hasFirstPrompt) be
    // silently overwritten by a call meant only for a started conversation.
    const conv = store.create('sage')
    const listener = vi.fn()
    store.subscribe(listener)

    store.rebindPreference(conv.id, 'adventurer')

    expect(store.get(conv.id)).toMatchObject({ boundPreference: null, modelPreference: 'auto' })
    expect(listener).not.toHaveBeenCalled()
  })

  it('rebindPreference to the preference already bound is a silent no-op', () => {
    const conv = store.create('sage')
    store.recordFirstPrompt(conv.id, 'What is a basilisk?', 'adventurer')
    const listener = vi.fn()
    store.subscribe(listener)

    store.rebindPreference(conv.id, 'adventurer')

    expect(listener).not.toHaveBeenCalled()
  })

  it('rebindPreference on an unknown id is a silent no-op', () => {
    const listener = vi.fn()
    store.subscribe(listener)
    expect(() => store.rebindPreference('not-a-real-id', 'adventurer')).not.toThrow()
    expect(listener).not.toHaveBeenCalled()
  })

  it('rebindPreference does not affect other conversations', () => {
    const a = store.create('sage')
    const b = store.create('sage')
    store.recordFirstPrompt(a.id, 'a?', 'traveller')
    store.recordFirstPrompt(b.id, 'b?', 'traveller')
    store.rebindPreference(a.id, 'adventurer')
    expect(store.get(b.id)?.boundPreference).toBe('traveller')
  })

  it('list filters by mode — sage conversations do not appear under spell', () => {
    store.create('sage')
    store.create('spell')
    store.create('sage')

    const sageConvs = store.list('sage')
    const spellConvs = store.list('spell')

    expect(sageConvs).toHaveLength(2)
    expect(spellConvs).toHaveLength(1)
    expect(sageConvs.every((c) => c.mode === 'sage')).toBe(true)
    expect(spellConvs.every((c) => c.mode === 'spell')).toBe(true)
  })

  it('auto-title: firstPrompt sets the title', () => {
    const conv = store.create('sage', 'What is a basilisk?')
    expect(conv.title).toBe('What is a basilisk?')
  })

  it('auto-title: truncates at 40 chars', () => {
    const longPrompt = 'This is a very long prompt that exceeds the forty character limit for titles'
    const conv = store.create('sage', longPrompt)
    expect(conv.title.length).toBeLessThanOrEqual(40)
    expect(conv.title).toBe(longPrompt.slice(0, 40).trim())
  })

  it('auto-title: no firstPrompt yields "New conversation"', () => {
    const conv = store.create('rules')
    expect(conv.title).toBe('New conversation')
  })

  it('keeps the first prompt as the fallback when a custom title is cleared', () => {
    const conv = store.create('sage')

    store.recordFirstPrompt(conv.id, '  What is a basilisk and how does its gaze work?  ')
    expect(store.get(conv.id)?.title).toBe('What is a basilisk and how does its gaze')

    store.rename(conv.id, '  Basilisk lore  ')
    expect(store.get(conv.id)?.title).toBe('Basilisk lore')

    store.recordFirstPrompt(conv.id, 'This later prompt must not replace the fallback')
    store.rename(conv.id, '   ')
    expect(store.get(conv.id)?.title).toBe('What is a basilisk and how does its gaze')
  })

  it('rename updates the title', () => {
    const conv = store.create('sage')
    store.rename(conv.id, 'Dragon Lore')
    const [updated] = store.list('sage')
    expect(updated.title).toBe('Dragon Lore')
  })

  it('remove deletes the conversation', () => {
    const conv = store.create('sage')
    expect(store.list('sage')).toHaveLength(1)
    store.remove(conv.id)
    expect(store.list('sage')).toHaveLength(0)
  })

  it('per-mode isolation: sage and spell conversations are separate', () => {
    const sage1 = store.create('sage', 'Sage question')
    const spell1 = store.create('spell', 'Spell question')
    const gm1 = store.create('gm', 'GM question')

    expect(store.list('sage')).toEqual([sage1])
    expect(store.list('spell')).toEqual([spell1])
    expect(store.list('gm')).toEqual([gm1])
    expect(store.list('rules')).toHaveLength(0)
  })

  it('rename does not affect other conversations', () => {
    const a = store.create('sage', 'First')
    const b = store.create('sage', 'Second')
    store.rename(a.id, 'Renamed')
    const list = store.list('sage')
    expect(list.find((c) => c.id === a.id)?.title).toBe('Renamed')
    expect(list.find((c) => c.id === b.id)?.title).toBe('Second')
  })

  it('remove does not affect other conversations', () => {
    const a = store.create('sage', 'First')
    const b = store.create('sage', 'Second')
    store.remove(a.id)
    const list = store.list('sage')
    expect(list).toHaveLength(1)
    expect(list[0].id).toBe(b.id)
  })

  it('notifies once per successful mutation and honors unsubscribe', () => {
    const listener = vi.fn()
    const unsubscribe = store.subscribe(listener)

    const conv = store.create('sage')
    store.rename(conv.id, 'Renamed')
    store.rename('missing', 'Ignored')

    expect(listener).toHaveBeenCalledTimes(2)
    expect(store.getSnapshot()).toBe(2)

    unsubscribe()
    store.remove(conv.id)
    expect(listener).toHaveBeenCalledTimes(2)
    expect(store.getSnapshot()).toBe(3)
  })
})

// ── 02t.7 — LocalStorageConversationStore robustness ──────────────────────────
// jsdom 29 ships a localStorage that may not expose every method in the runner;
// use an in-memory stub so these tests are hermetic (mirrors theme.test.tsx).

describe('LocalStorageConversationStore', () => {
  function makeLocalStorageStub() {
    let store: Record<string, string> = {}
    return {
      getItem: (key: string) => store[key] ?? null,
      setItem: (key: string, value: string) => { store[key] = value },
      removeItem: (key: string) => { delete store[key] },
      clear: () => { store = {} },
      get length() { return Object.keys(store).length },
      key: (index: number) => Object.keys(store)[index] ?? null,
    }
  }
  let lsMock: ReturnType<typeof makeLocalStorageStub>
  let store: LocalStorageConversationStore

  beforeEach(() => {
    lsMock = makeLocalStorageStub()
    vi.stubGlobal('localStorage', lsMock)
    store = new LocalStorageConversationStore()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('persists conversations across instances (round-trips through localStorage)', () => {
    const conv = store.create('sage', 'What is a basilisk?')
    // A fresh instance reads the same backing store.
    const reloaded = new LocalStorageConversationStore()
    const list = reloaded.list('sage')
    expect(list).toHaveLength(1)
    expect(list[0].id).toBe(conv.id)
    expect(list[0].title).toBe('What is a basilisk?')
  })

  it('list filters by mode', () => {
    store.create('sage')
    store.create('spell')
    expect(store.list('sage')).toHaveLength(1)
    expect(store.list('spell')).toHaveLength(1)
    expect(store.list('gm')).toHaveLength(0)
  })

  it('rename and remove persist', () => {
    const conv = store.create('sage', 'Original')
    store.rename(conv.id, 'Renamed')
    expect(new LocalStorageConversationStore().list('sage')[0].title).toBe('Renamed')
    store.remove(conv.id)
    expect(new LocalStorageConversationStore().list('sage')).toHaveLength(0)
  })

  it('rebindPreference persists — a heal survives a reload (agent-forge-harness-j9w)', () => {
    const conv = store.create('sage')
    store.recordFirstPrompt(conv.id, 'What is a basilisk?', 'traveller')
    store.rebindPreference(conv.id, 'adventurer')

    const reloaded = new LocalStorageConversationStore()
    expect(reloaded.get(conv.id)).toMatchObject({
      boundPreference: 'adventurer', modelPreference: 'adventurer',
    })
  })

  it('persists the first-prompt fallback through custom and blank renames', () => {
    const conv = store.create('sage')
    store.recordFirstPrompt(conv.id, 'What is a basilisk?')
    store.rename(conv.id, '  Basilisk lore  ')

    const reloaded = new LocalStorageConversationStore()
    expect(reloaded.get(conv.id)?.title).toBe('Basilisk lore')

    reloaded.rename(conv.id, '   ')
    expect(new LocalStorageConversationStore().get(conv.id)?.title).toBe(
      'What is a basilisk?',
    )
  })

  it('load() tolerates corrupt JSON without throwing', () => {
    lsMock.setItem('game-guide-ai:conversations', '{not valid json')
    expect(() => store.list('sage')).not.toThrow()
    expect(store.list('sage')).toEqual([])
  })

  it('migrates conversations from the pre-rename key (rag-chat:conversations)', () => {
    const legacy = [{ id: 'x', mode: 'sage', title: 'Old chat', createdAt: '2026-01-01T00:00:00.000Z' }]
    lsMock.setItem('rag-chat:conversations', JSON.stringify(legacy))
    // A store for a REAL identity reads the legacy key, returns its rows, and
    // moves them onto that account's namespaced key (x5bz.2), consuming the old one.
    expect(new LocalStorageConversationStore('alice@example.com').list('sage')).toHaveLength(1)
    expect(lsMock.getItem('game-guide-ai:conversations:alice@example.com'))
      .toBe(JSON.stringify(legacy))
    expect(lsMock.getItem('rag-chat:conversations')).toBeNull()
  })

  it('never migrates into the guest bucket while the session is still resolving', () => {
    const legacy = [{ id: 'x', mode: 'sage', title: 'Old chat', createdAt: '2026-01-01T00:00:00.000Z' }]
    lsMock.setItem('game-guide-ai:conversations', JSON.stringify(legacy))

    // The app stays interactive while /auth/me is in flight, so a returning user
    // can hit the store as "guest". Migrating then would strand their real
    // account's conversations in the guest bucket.
    expect(new LocalStorageConversationStore('guest').list('sage')).toEqual([])
    expect(lsMock.getItem('game-guide-ai:conversations')).toBe(JSON.stringify(legacy))

    // Once the identity resolves, the migration happens for the real account.
    expect(new LocalStorageConversationStore('alice@example.com').list('sage')).toHaveLength(1)
    expect(lsMock.getItem('game-guide-ai:conversations')).toBeNull()
  })

  it('keeps each account\'s conversations separate', () => {
    const alice = new LocalStorageConversationStore('alice@example.com')
    alice.create('sage', 'alice secret prompt')
    // A different signed-in identity must not see it — one shared key used to
    // leak conversation ids and prompt-derived titles to the next user.
    expect(new LocalStorageConversationStore('bob@example.com').list('sage')).toEqual([])
    expect(alice.list('sage')).toHaveLength(1)
  })

  it('migrates a pre-auth un-namespaced list onto the account key, once', () => {
    const shared = [{ id: 'y', mode: 'sage', title: 'Pre-auth', createdAt: '2026-01-01T00:00:00.000Z' }]
    lsMock.setItem('game-guide-ai:conversations', JSON.stringify(shared))
    // The first account to load adopts it...
    expect(new LocalStorageConversationStore('alice@example.com').list('sage')).toHaveLength(1)
    // ...and it is consumed, so a second account does NOT also inherit it.
    expect(lsMock.getItem('game-guide-ai:conversations')).toBeNull()
    expect(new LocalStorageConversationStore('bob@example.com').list('sage')).toEqual([])
  })

  it('normalizes legacy rows without deleting them or losing their visible titles', () => {
    const legacy = [
      { id: 'old', mode: 'sage', title: 'Old chat', createdAt: '2026-01-01T00:00:00.000Z' },
      { id: 'new', mode: 'sage', title: 'New conversation', createdAt: '2026-01-02T00:00:00.000Z' },
    ]
    lsMock.setItem('game-guide-ai:conversations', JSON.stringify(legacy))
    // A real identity, since the pre-auth list is only migrated once the
    // account is known (never into the guest bucket).
    const store = new LocalStorageConversationStore('alice@example.com')

    expect(store.get('old')).toMatchObject({
      title: 'Old chat',
      derivedTitle: 'Old chat',
      customTitle: null,
      hasFirstPrompt: true,
    })

    store.recordFirstPrompt('new', 'A fresh question')
    expect(store.get('new')?.title).toBe('A fresh question')
    expect(store.list('sage')).toHaveLength(2)
    // b8o.2: a legacy row (predates the field entirely) defaults to 'auto'.
    expect(store.get('old')?.modelPreference).toBe('auto')
  })

  it('persists modelPreference across instances (round-trips through localStorage)', () => {
    const userId = 'alice@example.com'
    const a = new LocalStorageConversationStore(userId)
    const conv = a.create('sage')
    a.setModelPreference(conv.id, 'gpt-4o-mini')

    const b = new LocalStorageConversationStore(userId)
    expect(b.get(conv.id)?.modelPreference).toBe('gpt-4o-mini')
  })

  it('records the preference a first prompt was sent with, once, and persists it (agent-forge-harness-bta)', () => {
    const userId = 'alice@example.com'
    const a = new LocalStorageConversationStore(userId)
    const conv = a.create('sage', undefined, 'traveller')
    expect(a.get(conv.id)?.boundPreference).toBeNull()

    a.recordFirstPrompt(conv.id, 'What is a basilisk?', 'traveller')
    a.recordFirstPrompt(conv.id, 'And a cockatrice?', 'auto')

    const b = new LocalStorageConversationStore(userId)
    expect(b.get(conv.id)?.boundPreference).toBe('traveller')
  })

  it('reads a started row stored before bta as bound to nothing recorded (agent-forge-harness-bta)', () => {
    const rows = [
      { id: 'pre-bta', mode: 'sage', title: 'How does grappling work?', createdAt: '2026-01-01T00:00:00.000Z',
        derivedTitle: 'How does grappling work?', customTitle: null, hasFirstPrompt: true, modelPreference: 'gpt-4o-mini' },
    ]
    lsMock.setItem('game-guide-ai:conversations:alice@example.com', JSON.stringify(rows))
    const store = new LocalStorageConversationStore('alice@example.com')
    expect(store.get('pre-bta')).toMatchObject({ modelPreference: 'gpt-4o-mini', boundPreference: null })
  })

  it('create() does not throw when the write fails (quota exceeded) and warns instead', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    lsMock.setItem = () => {
      throw new DOMException('quota exceeded', 'QuotaExceededError')
    }

    // The operation must not crash the caller (no silent unhandled exception).
    expect(() => store.create('sage', 'overflow')).not.toThrow()
    // The failure is surfaced, not swallowed silently.
    expect(warn).toHaveBeenCalled()
  })
})

describe('ConversationStoreProvider', () => {
  it('keeps its default store stable across provider rerenders', () => {
    const observed: ReturnType<typeof useConversationStore>[] = []

    function Probe({ label }: { label: string }) {
      observed.push(useConversationStore())
      return React.createElement('span', null, label)
    }

    const view = render(
      React.createElement(
        ConversationStoreProvider,
        null,
        React.createElement(Probe, { label: 'first' }),
      ),
    )
    view.rerender(
      React.createElement(
        ConversationStoreProvider,
        null,
        React.createElement(Probe, { label: 'second' }),
      ),
    )

    expect(observed.at(-1)).toBe(observed[0])
  })
})
