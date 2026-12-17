import type { ChatMode } from '../api'

export interface Conversation {
  id: string
  mode: ChatMode
  title: string
  derivedTitle: string
  customTitle: string | null
  hasFirstPrompt: boolean
  createdAt: string
  /** "auto" or a specific enabled catalog alias (b8o.2). Mirrors
   * ChatRequest.model_preference — editable freely before the first prompt;
   * a change after that starts a new conversation instead (D6, plan's
   * "Conversation affinity"), enforced by the UI, not this store. */
  modelPreference: string
  /** The preference its FIRST prompt was sent with — what the server bound the
   * conversation to (D6) — recorded by `recordFirstPrompt` and never changed
   * by the UI itself after. Null before the first prompt, and for a row that
   * sent its first prompt before agent-forge-harness-bta, when the pane
   * always posted 'auto' (so the server bound 'auto', whatever
   * `modelPreference` says).
   *
   * The ONE exception: `rebindPreference` (agent-forge-harness-j9w), called
   * when the SERVER itself moved this conversation off a manual pick it has
   * since retired — never from a client request, so it does not reopen D6's
   * "a later change fails or silently diverges" concern; it is the server
   * telling this store what it already decided. */
  boundPreference: string | null
}

const NEW_CONVERSATION_TITLE = 'New conversation'

const TITLE_WHITESPACE_OR_CONTROL = /[\s\p{Cc}]+/gu
const TITLE_LEADING_MARKER = /^[\s\p{Cc}]*(?:#{1,6}|>+)[\s\p{Cc}]*/u

// Repeated until nothing changes: removing one marker can join the halves of
// another ("~__~" would otherwise leave "~~"). A single underscore stays, so
// snake_case survives.
function stripEmphasisMarkers(text: string): string {
  let current = text
  for (;;) {
    const next = current.replace(/[*`]|~~|_{2,}/g, '')
    if (next === current) return current
    current = next
  }
}

function stripLeadingMarkers(text: string): string {
  let current = text
  for (;;) {
    const next = current.replace(TITLE_LEADING_MARKER, '')
    if (next === current) return current
    current = next
  }
}

/** The title is rendered as plain text in the left navigation, so markdown
 * syntax would show literally; collapse whitespace and control characters onto
 * one line and cut on code points so astral characters are never split. */
export function deriveConversationTitle(prompt: string): string {
  const singleLine = stripLeadingMarkers(stripEmphasisMarkers(prompt))
    .replace(TITLE_WHITESPACE_OR_CONTROL, ' ')
    .trim()
  const truncated = Array.from(singleLine).slice(0, 40).join('').trim()
  return truncated || NEW_CONVERSATION_TITLE
}

function isChatMode(value: unknown): value is ChatMode {
  return value === 'sage' || value === 'spell' || value === 'rules' || value === 'gm'
}

function normalizeConversation(value: unknown): Conversation | null {
  if (typeof value !== 'object' || value === null) return null
  const row = value as Record<string, unknown>
  if (
    typeof row.id !== 'string'
    || !isChatMode(row.mode)
    || typeof row.title !== 'string'
    || typeof row.createdAt !== 'string'
  ) {
    return null
  }

  const legacyTitle = row.title.trim() || NEW_CONVERSATION_TITLE
  const derivedTitle =
    typeof row.derivedTitle === 'string'
      ? row.derivedTitle.trim() || NEW_CONVERSATION_TITLE
      : legacyTitle
  const customTitle =
    typeof row.customTitle === 'string' && row.customTitle.trim()
      ? row.customTitle.trim()
      : null
  const hasFirstPrompt =
    typeof row.hasFirstPrompt === 'boolean'
      ? row.hasFirstPrompt
      : legacyTitle !== NEW_CONVERSATION_TITLE
  // Legacy rows (predate b8o.2 entirely) default to 'auto' — the same
  // default the backend uses for an omitted model_preference.
  const modelPreference =
    typeof row.modelPreference === 'string' && row.modelPreference ? row.modelPreference : 'auto'
  const boundPreference =
    hasFirstPrompt && typeof row.boundPreference === 'string' && row.boundPreference
      ? row.boundPreference
      : null

  return {
    id: row.id,
    mode: row.mode,
    title: customTitle ?? derivedTitle,
    derivedTitle,
    customTitle,
    hasFirstPrompt,
    createdAt: row.createdAt,
    modelPreference,
    boundPreference,
  }
}

function createConversation(
  mode: ChatMode, firstPrompt?: string, modelPreference: string = 'auto',
  id: string = crypto.randomUUID(),
): Conversation {
  const derivedTitle = deriveConversationTitle(firstPrompt ?? '')
  return {
    id,
    mode,
    title: derivedTitle,
    derivedTitle,
    customTitle: null,
    hasFirstPrompt: Boolean(firstPrompt?.trim()),
    createdAt: new Date().toISOString(),
    modelPreference,
    // A row created already holding a first prompt was not sent through
    // `recordFirstPrompt`, so what bound it is not known here.
    boundPreference: null,
  }
}

function setModelPreference(
  rows: Conversation[],
  id: string,
  modelPreference: string,
): Conversation[] | null {
  return updateConversation(rows, id, (conversation) => (
    conversation.modelPreference === modelPreference
      ? conversation
      : { ...conversation, modelPreference }
  ))
}

function updateConversation(
  rows: Conversation[],
  id: string,
  update: (conversation: Conversation) => Conversation,
): Conversation[] | null {
  const index = rows.findIndex((conversation) => conversation.id === id)
  if (index === -1) return null
  const current = rows[index]
  const updated = update(current)
  if (updated === current) return null
  const next = [...rows]
  next[index] = updated
  return next
}

function recordFirstPrompt(
  rows: Conversation[],
  id: string,
  prompt: string,
  sentPreference: string | undefined,
): Conversation[] | null {
  if (!prompt.trim()) return null
  return updateConversation(rows, id, (conversation) => {
    if (conversation.hasFirstPrompt) return conversation
    const derivedTitle = deriveConversationTitle(prompt)
    return {
      ...conversation,
      title: conversation.customTitle ?? derivedTitle,
      derivedTitle,
      hasFirstPrompt: true,
      boundPreference: sentPreference ?? null,
    }
  })
}

function adoptConversation(
  rows: Conversation[], id: string, mode: ChatMode, prompt: string, sentPreference: string,
): Conversation[] | null {
  if (rows.some((row) => row.id === id)) return recordFirstPrompt(rows, id, prompt, sentPreference)
  return [...rows, {
    ...createConversation(mode, prompt, sentPreference, id), boundPreference: sentPreference,
  }]
}

/** The server's own heal of a retired manual pick (j9w) — moves
 * `boundPreference` (what the NEXT turn sends) and `modelPreference` (what
 * ModelPicker shows) together onto the healed preference, so this
 * conversation stops naming the retired one on its own. A no-op before the
 * first prompt (nothing bound yet to heal) or once already at `preference`. */
function rebindPreference(
  rows: Conversation[],
  id: string,
  preference: string,
): Conversation[] | null {
  return updateConversation(rows, id, (conversation) => (
    !conversation.hasFirstPrompt || conversation.boundPreference === preference
      ? conversation
      : { ...conversation, boundPreference: preference, modelPreference: preference }
  ))
}

function renameConversation(
  rows: Conversation[],
  id: string,
  title: string,
): Conversation[] | null {
  const customTitle = title.trim() || null
  return updateConversation(rows, id, (conversation) => ({
    ...conversation,
    title: customTitle ?? conversation.derivedTitle,
    customTitle,
  }))
}

export interface ConversationStore {
  list(mode: ChatMode): Conversation[]
  get(id: string): Conversation | undefined
  create(mode: ChatMode, firstPrompt?: string, modelPreference?: string): Conversation
  adopt(id: string, mode: ChatMode, prompt: string, sentPreference: string): void
  recordFirstPrompt(id: string, prompt: string, sentPreference?: string): void
  rename(id: string, title: string): void
  setModelPreference(id: string, modelPreference: string): void
  /** j9w: the server rebound this conversation off a retired manual pick —
   * bring `boundPreference`/`modelPreference` onto what it rebound to. */
  rebindPreference(id: string, preference: string): void
  remove(id: string): void
  subscribe(listener: () => void): () => void
  getSnapshot(): number
}

abstract class ObservableConversationStore {
  private revision = 0
  private readonly listeners = new Set<() => void>()

  readonly getSnapshot = (): number => this.revision

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  protected notifyChanged(): void {
    this.revision += 1
    this.listeners.forEach((listener) => listener())
  }
}

export class MemoryConversationStore
  extends ObservableConversationStore
  implements ConversationStore {
  private convs: Conversation[] = []

  list(mode: ChatMode): Conversation[] {
    return this.convs.filter((c) => c.mode === mode)
  }

  create(mode: ChatMode, firstPrompt?: string, modelPreference?: string): Conversation {
    const conversation = createConversation(mode, firstPrompt, modelPreference)
    this.convs = [...this.convs, conversation]
    this.notifyChanged()
    return conversation
  }

  get(id: string): Conversation | undefined {
    return this.convs.find((c) => c.id === id)
  }

  adopt(id: string, mode: ChatMode, prompt: string, sentPreference: string): void {
    const next = adoptConversation(this.convs, id, mode, prompt, sentPreference)
    if (next === null) return
    this.convs = next
    this.notifyChanged()
  }

  recordFirstPrompt(id: string, prompt: string, sentPreference?: string): void {
    const next = recordFirstPrompt(this.convs, id, prompt, sentPreference)
    if (next === null) return
    this.convs = next
    this.notifyChanged()
  }

  rename(id: string, title: string): void {
    const next = renameConversation(this.convs, id, title)
    if (next === null) return
    this.convs = next
    this.notifyChanged()
  }

  setModelPreference(id: string, modelPreference: string): void {
    const next = setModelPreference(this.convs, id, modelPreference)
    if (next === null) return
    this.convs = next
    this.notifyChanged()
  }

  rebindPreference(id: string, preference: string): void {
    const next = rebindPreference(this.convs, id, preference)
    if (next === null) return
    this.convs = next
    this.notifyChanged()
  }

  remove(id: string): void {
    const next = this.convs.filter((c) => c.id !== id)
    if (next.length === this.convs.length) return
    this.convs = next
    this.notifyChanged()
  }
}

const STORAGE_KEY = 'game-guide-ai:conversations'
// Pre-rename key (project was "rag-chat"). Migrated on first load so existing
// users keep their saved conversations. Safe to remove once no clients hold it.
const LEGACY_STORAGE_KEY = 'rag-chat:conversations'

/** The signed-out / not-yet-known identity. */
export const GUEST_USER_ID = 'guest'

/** Per-account storage key (x5bz.2). Conversation ids and prompt-derived titles
 * are user data: one shared key meant the next person to sign in on the same
 * browser saw the previous user's conversation list. */
export function conversationsStorageKey(userId: string): string {
  return `${STORAGE_KEY}:${userId}`
}

export class LocalStorageConversationStore
  extends ObservableConversationStore
  implements ConversationStore {
  private readonly userId: string

  /** `userId` scopes the storage key. Defaults to the signed-out bucket so the
   * store is still usable before the session resolves. */
  constructor(userId: string = 'guest') {
    super()
    this.userId = userId
  }

  private get storageKey(): string {
    return conversationsStorageKey(this.userId)
  }

  private load(): Conversation[] {
    try {
      const parsed: unknown = JSON.parse(
        localStorage.getItem(this.storageKey) ?? this.migrateLegacy() ?? '[]',
      )
      if (!Array.isArray(parsed)) return []
      return parsed
        .map(normalizeConversation)
        .filter((row): row is Conversation => row !== null)
    } catch {
      return []
    }
  }

  // One-time move of conversations stored under a pre-auth key onto this
  // account's key. Covers both the pre-rename `rag-chat:` key and the shared,
  // un-namespaced `game-guide-ai:conversations` key that predates per-user
  // scoping. Consumed (removed) so it can't also surface for a second account.
  //
  // NEVER migrates into the guest bucket. Migrating there would consume the
  // shared key into `...:guest` and strand the real account's conversations
  // once its identity arrived. `App` now holds a loading gate until `/auth/me`
  // resolves, so no *user* can reach the store first — but this store does not
  // depend on that: it defaults to the guest id, so any caller constructed
  // before the identity is known would still hit this path. Waiting costs
  // nothing — the next load under the real identity migrates.
  private migrateLegacy(): string | null {
    if (this.userId === GUEST_USER_ID) return null
    for (const key of [STORAGE_KEY, LEGACY_STORAGE_KEY]) {
      const legacy = localStorage.getItem(key)
      if (legacy === null) continue
      try {
        localStorage.setItem(this.storageKey, legacy)
        localStorage.removeItem(key)
      } catch {
        // Quota/availability errors: still return the payload so this session reads it.
      }
      return legacy
    }
    return null
  }

  private save(rows: Conversation[]): boolean {
    try {
      localStorage.setItem(this.storageKey, JSON.stringify(rows))
      return true
    } catch (err) {
      // setItem throws when the quota is exceeded (common on mobile) or storage
      // is unavailable (private mode). Surface it as a warning rather than letting
      // it bubble up and crash the create/rename/remove call that triggered it.
      console.warn('[conversationStore] failed to persist conversations to localStorage:', err)
      return false
    }
  }

  list(mode: ChatMode): Conversation[] {
    return this.load().filter((c) => c.mode === mode)
  }

  get(id: string): Conversation | undefined {
    return this.load().find((c) => c.id === id)
  }

  create(mode: ChatMode, firstPrompt?: string, modelPreference?: string): Conversation {
    const conversation = createConversation(mode, firstPrompt, modelPreference)
    if (this.save([...this.load(), conversation])) this.notifyChanged()
    return conversation
  }

  recordFirstPrompt(id: string, prompt: string, sentPreference?: string): void {
    const next = recordFirstPrompt(this.load(), id, prompt, sentPreference)
    if (next !== null && this.save(next)) this.notifyChanged()
  }

  adopt(id: string, mode: ChatMode, prompt: string, sentPreference: string): void {
    const next = adoptConversation(this.load(), id, mode, prompt, sentPreference)
    if (next !== null && this.save(next)) this.notifyChanged()
  }

  rename(id: string, title: string): void {
    const next = renameConversation(this.load(), id, title)
    if (next !== null && this.save(next)) this.notifyChanged()
  }

  setModelPreference(id: string, modelPreference: string): void {
    const next = setModelPreference(this.load(), id, modelPreference)
    if (next !== null && this.save(next)) this.notifyChanged()
  }

  rebindPreference(id: string, preference: string): void {
    const next = rebindPreference(this.load(), id, preference)
    if (next !== null && this.save(next)) this.notifyChanged()
  }

  remove(id: string): void {
    const rows = this.load()
    const next = rows.filter((c) => c.id !== id)
    if (next.length !== rows.length && this.save(next)) this.notifyChanged()
  }
}
