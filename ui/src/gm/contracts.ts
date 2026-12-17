/**
 * Workbench wire contract, v1 (1kg.1.2) — the Zod half.
 *
 * It mirrors `service/workbench_contracts.py`, and both are pinned by the shared
 * fixtures in `contracts/workbench/v1`. The decisions behind the shapes are in
 * `docs/adr/gm-workbench-interactions.md`; conventions and forward-version rules
 * are in `docs/workbench-wire-contract.md`.
 *
 * The one deliberate difference from the server: **a client tolerates what a
 * newer server may add.** Response objects strip unknown fields instead of
 * rejecting them, and an error `code` is any well-formed string. Anything the
 * client cannot understand becomes a placeholder through the `parse*` readers
 * at the end of this file — never a crash, and never a guess (X-8, RAIL-24).
 * Requests are the opposite: the client builds them, so they are strict.
 *
 * Wire keys stay snake_case here. `adapters.ts` is the one place they meet the
 * design system's camelCase props.
 */

import { z } from 'zod'
import type { ZodType } from 'zod'
import {
  ChatModeSchema,
  SourceSchema,
  SpellContentSchema,
  StatBlockContentSchema,
  SuggestionSchema,
} from '../schemas'

export const CONTRACT_VERSION = 1

/** Decision RAIL-6, counted in code points after trimming. */
export const BRIEF_MAX_CHARS = 2000
/** Decision RAIL-8. */
export const SUGGESTION_BRIEF_MAX_CHARS = 200
export const PROSE_MAX_CHARS = 4000
export const MAX_SUGGESTIONS = 3
/** A ceiling on a stored prompt or answer, so a page has a bounded size. */
export const CHAT_TEXT_MAX_CHARS = 100_000
export const MAX_SOURCES = 50
export const TIMELINE_PAGE_MAX_ITEMS = 100

/** The card payloads' bounds (1kg.4.3), in code points: the same numbers as
 * workbench_contracts.py, pinned on both sides by the fixtures. Every list's
 * minimum is 1, so an empty card validates nowhere. */
export const CARD_TITLE_MAX_CHARS = 200
export const LOOT_MAX_ITEMS = 20
export const LOOT_VALUE_MAX_CHARS = 60
export const LOOT_NOTE_MAX_CHARS = 500
export const LOOT_QUANTITY_MAX = 1_000_000
export const NAMES_MAX_ENTRIES = 20
export const NAME_MAX_CHARS = 80
export const NAME_NOTE_MAX_CHARS = 200
export const HOOKS_MAX_ENTRIES = 5
export const HOOK_TITLE_MAX_CHARS = 120
export const HOOK_TEXT_MAX_CHARS = 1000
export const RULES_ANSWER_MAX_CHARS = PROSE_MAX_CHARS
export const RULES_MAX_CITATIONS = 8
/** An inline citation marker in a rules answer; the pattern text is
 * byte-identical in workbench_contracts.py. One or two digits, so `[1d6]` and
 * `[DC 15]` are not markers. */
export const RULES_MARKER = /\[(\d{1,2})\]/g

/** Ceilings per field kind; 1kg.5.3 may set tighter caps per type. */
export const TEXT_FIELD_MAX_CHARS = 200
export const PROSE_FIELD_MAX_CHARS = 20_000
export const LIST_FIELD_MAX_ITEMS = 100
export const LIST_ITEM_MAX_CHARS = 2000
/** An `integer` field holds a count, a score or a budget — never an id and never
 * a revision: a range a person could type, wide enough for an XP budget. */
export const INTEGER_FIELD_MIN = -1_000_000
export const INTEGER_FIELD_MAX = 1_000_000
/** A 5e ability score. `0` because a creature can lack an ability outright. */
export const ABILITY_SCORE_MIN = 0
export const ABILITY_SCORE_MAX = 99
export const MAX_CHANGED_FIELDS = 64
/** CANVAS-27 pages history by 20 and LIB-23 the library by 25; a page may hold up to 50. */
export const HISTORY_PAGE_MAX_ITEMS = 50
export const LIBRARY_PAGE_MAX_ITEMS = 50
/** Decision LIB-20. */
export const SEARCH_MIN_CHARS = 2
export const SEARCH_MAX_CHARS = 100
export const WRITE_REVISION_MAX = Number.MAX_SAFE_INTEGER
export const VERSION_NUMBER_MAX = 1_000_000

// Field and collection ceilings checked against the shared wire registry.
export const ERROR_MESSAGE_MAX_CHARS = 500
export const ERROR_FIELD_MAX_CHARS = 64
export const ERROR_RETRY_AFTER_MAX_S = 86_400
export const ERROR_IN_FLIGHT_MAX_ITEMS = 8
export const SUGGESTION_LABEL_MAX_CHARS = 60
export const DOCUMENT_LINK_TITLE_MAX_CHARS = 200
export const ALT_MAX_CHARS = 300
export const ASSET_REF_MAX_SIDE = 20_000
export const INVOCATION_ATTEMPT_MAX = 100
export const DOCUMENT_TYPE_VERSION_MAX = 1000
export const BIBLIOGRAPHIC_PAGE_MAX = 2_147_483_647
export const TABLE_PLAYING_HANDLES_MAX = 2
export const GM_PRESENCE_ALIAS_MAX_CHARS = 60
export const GM_PRESENCE_COUNT_MAX = 1000
export const GM_SNAPSHOT_MAX_FRAMES = 200
export const TABLE_SNAPSHOT_MAX_FRAMES = 50
export const TABLE_EVENT_MAX_SLOTS = 2

// ── Closed vocabularies (pinned by contracts/workbench/v1/registry.json) ─────

export const TOOL_IDS = [
  'npc', 'monster', 'loot', 'names', 'rules', 'portrait', 'encounter', 'hooks', 'recap', 'map',
] as const
export type ToolId = (typeof TOOL_IDS)[number]

export const RESULT_KINDS = ['card', 'document', 'media'] as const
export type ResultKind = (typeof RESULT_KINDS)[number]

/** A closed union, one kind per card tool (1kg.4.3). */
export const CARD_KINDS = ['stat_block', 'loot', 'names', 'rules', 'hooks'] as const
export type CardKind = (typeof CARD_KINDS)[number]

export const DOCUMENT_TYPE_IDS = [
  'npc', 'statblock', 'handout', 'session-notes', 'quest-log', 'character-sheet', 'lore', 'encounter',
] as const
export type DocumentTypeId = (typeof DOCUMENT_TYPE_IDS)[number]

export const LIBRARY_CATEGORIES = ['npcs', 'bestiary', 'documents', 'session-log', 'cues'] as const
export type LibraryCategory = (typeof LIBRARY_CATEGORIES)[number]

/** `unknown` is deliberately absent: it is a client-only state (RAIL-21). */
export const INVOCATION_STATUSES = ['working', 'done', 'failed', 'cancelled'] as const
export type InvocationStatus = (typeof INVOCATION_STATUSES)[number]

export type BriefPolicy = 'required' | 'optional'

export const ENTRY_KINDS = ['chat', 'tool', 'edit', 'session_divider', 'opaque', 'attached_cue', 'attached_image'] as const
export type EntryKind = (typeof ENTRY_KINDS)[number]

/** What a document field holds. A kind is a registry fact and never appears on
 * the wire; 1kg.5.3 adds kinds as it defines the types that need them. */
export const FIELD_KINDS = ['text', 'prose', 'text_list', 'asset', 'integer', 'abilities', 'entry_list'] as const
export type FieldKind = (typeof FIELD_KINDS)[number]

/** Decision AUD-1: one GM per campaign, and players cannot write. */
export const AUTHORS = ['gm', 'assistant'] as const
/** The SelectionBar's complete requests (CANVAS-23). */
export const EDIT_ACTIONS = ['rewrite', 'shorter', 'darker'] as const
/** Decision LIB-22. */
export const LIBRARY_SORTS = ['recent', 'name'] as const

export const SESSION_BOUNDARIES = ['start', 'end'] as const
export const OPAQUE_REASONS = ['newer_version', 'unreadable'] as const

/** The discriminators an edit carries. A newer server may add to any of them. */
export const EDIT_OUTCOMES = ['changed', 'no_change'] as const
export const EDIT_SCOPE_KINDS = ['document', 'field', 'selection'] as const
export const EDIT_INSTRUCTION_KINDS = ['text', 'action'] as const

/** The codes this client knows. A newer server may send others; see `isKnownErrorCode`. */
export const KNOWN_ERROR_CODES = [
  'validation_failed', 'unsupported_schema_version', 'brief_required', 'brief_too_long', 'unknown_tool',
  'tool_disabled', 'edit_disabled', 'campaign_required', 'nothing_to_recap', 'not_found', 'forbidden', 'conflict',
  'cap_reached', 'throttled_user', 'throttled_daily', 'provider_failed', 'provider_timeout',
  'attempt_expired', 'backend_unavailable', 'already_linked', 'alias_taken', 'seat_not_open',
  'seat_not_accepted', 'seat_cap_reached', 'campaign_archived', 'reauth_failed', 'document_unsupported',
  'document_not_archived', 'inactive', 'cross_site', 'screen_limit', 'live_elsewhere', 'group_name_taken',
  'group_cap_reached', 'not_in_sources', 'link_taken', 'account_limit_reached',
] as const
export type KnownErrorCode = (typeof KNOWN_ERROR_CODES)[number]

export function isKnownErrorCode(code: string): code is KnownErrorCode {
  return (KNOWN_ERROR_CODES as readonly string[]).includes(code)
}

// ── Registry facts the validators need ───────────────────────────────────────
// Not the registry: 1kg.3.1 owns the full catalogue and extends registry.json.

export const TOOL_RESULT_KIND: Record<ToolId, ResultKind> = {
  npc: 'document',
  monster: 'card',
  loot: 'card',
  names: 'card',
  rules: 'card',
  portrait: 'media',
  encounter: 'document',
  hooks: 'card',
  recap: 'document',
  map: 'media',
}

/** Decision RAIL-5: only `recap` may run without a brief in v1. */
export const BRIEF_POLICY: Record<ToolId, BriefPolicy> = {
  npc: 'required',
  monster: 'required',
  loot: 'required',
  names: 'required',
  rules: 'required',
  portrait: 'required',
  encounter: 'required',
  hooks: 'required',
  recap: 'optional',
  map: 'required',
}

export const TOOL_CREATES_DOC_TYPE: Partial<Record<ToolId, DocumentTypeId>> = {
  npc: 'npc',
  encounter: 'encounter',
  recap: 'session-notes',
}

export const TOOL_CARD_KIND: Partial<Record<ToolId, CardKind>> = {
  monster: 'stat_block',
  loot: 'loot',
  names: 'names',
  rules: 'rules',
  hooks: 'hooks',
}

/** Decisions LIB-1 to LIB-6: membership is a registry fact, not a free field. */
export const DOC_TYPE_LIBRARY_CATEGORY: Record<DocumentTypeId, LibraryCategory> = {
  npc: 'npcs',
  statblock: 'bestiary',
  handout: 'documents',
  'session-notes': 'session-log',
  'quest-log': 'documents',
  'character-sheet': 'documents',
  lore: 'documents',
  encounter: 'documents',
}

/** Every document type has these. `name` is the title everywhere, and the one
 * field that cannot be empty (LIB-12). */
export const COMMON_FIELDS: Record<string, FieldKind> = {
  name: 'text',
  qualifier: 'text',
  tags: 'text_list',
}

/** A type's own fields, all eight declared (1kg.5.3). Nothing here says who may
 * SEE a field: the per-field rule in `registry.ts` does, following ED-5, and the
 * mask that acts on it is agent-forge-harness-1kg.1.6's. */
export const DOC_TYPE_FIELDS: Record<DocumentTypeId, Record<string, FieldKind>> = {
  npc: { portrait: 'asset', voice: 'text', tell: 'text', attitude: 'text', wants: 'prose', leverage: 'prose', if_attacked: 'prose', notes: 'prose', true_identity: 'prose' },
  statblock: { ac: 'integer', ac_note: 'text', hp: 'integer', hit_dice: 'text', speed: 'text', size: 'text', creature_type: 'text', alignment: 'text', abilities: 'abilities', saving_throws: 'text', skills: 'text', damage_immunities: 'text', condition_immunities: 'text', senses: 'text', languages: 'text', challenge_rating: 'text', xp: 'integer', traits: 'entry_list', actions: 'entry_list', bonus_actions: 'entry_list', reactions: 'entry_list', legendary_actions: 'entry_list' },
  handout: { portrait: 'asset', body: 'prose' },
  'session-notes': { session: 'integer', date: 'text', present: 'text_list', recap: 'prose', beats: 'text_list', loose_threads: 'text_list' },
  'quest-log': { open_threads: 'entry_list', cold_threads: 'entry_list', resolved_threads: 'entry_list' },
  'character-sheet': { portrait: 'asset', ac: 'integer', hp: 'integer', speed: 'text', abilities: 'abilities', features: 'entry_list', equipment: 'text_list', notes: 'prose' },
  lore: { region: 'text', era: 'text', status: 'text', summary: 'prose', history: 'prose', rumours: 'text_list' },
  encounter: { difficulty: 'text', xp_budget: 'integer', party_level: 'integer', setup: 'prose', combatants: 'entry_list', terrain: 'prose', outcome: 'prose' },
}

/** The revision of each type's field definitions that this client understands. */
export const DOC_TYPE_VERSION: Record<DocumentTypeId, number> = {
  npc: 1,
  statblock: 1,
  handout: 1,
  'session-notes': 1,
  'quest-log': 1,
  'character-sheet': 1,
  lore: 1,
  encounter: 1,
}

/**
 * LIB-12: "A stat block first asks for its name, AC and HP in a small dialog,
 * because a stat block without them is not valid; nothing is stored until they
 * are given." The keys a WRITE of each type must carry, present and not empty —
 * the type's own and the common ones together, which is why `name` appears on
 * all eight (it is a common field rule).
 *
 * The registry (`registry.ts`) is where the flag is DECLARED, per field. This
 * module cannot import it — the import runs the other way — so the set the
 * validator reads is here, and `registry.test.ts` pins it to `registry.json` for
 * every type. Two independent definitions of one safety fact is the defect that
 * pinning exists to prevent.
 *
 * The character sheet's own `ac` and `hp` are deliberately NOT here: the record
 * speaks of stat blocks, and a player character in progress is a legitimate
 * state — you name a character before you know its hit points.
 */
export const REQUIRED_FIELDS: Readonly<Record<DocumentTypeId, readonly string[]>> = {
  npc: ['name'],
  statblock: ['ac', 'hp', 'name'],
  handout: ['name'],
  'session-notes': ['name'],
  'quest-log': ['name'],
  'character-sheet': ['name'],
  lore: ['name'],
  encounter: ['name'],
}

/**
 * What one USE of an `integer` field narrows its kind to. An armour class is not
 * negative, and there is no session 0 or party level 0; the kind's own range
 * stays what it is, and a field may narrow it. Pinned to `registry.json` the
 * same way `REQUIRED_FIELDS` is.
 *
 * `statblock.xp` is absent on purpose. It is the one declared `integer` field
 * left at the kind's full range, which is what keeps `INTEGER_FIELD_MIN`
 * reachable through a declared field at all — and so keeps the shared boundary
 * fixtures that pin the floor honest.
 */
export const INTEGER_FIELD_BOUNDS: Readonly<Record<DocumentTypeId, Readonly<Record<string, readonly [number, number]>>>> = {
  npc: {},
  statblock: { ac: [0, INTEGER_FIELD_MAX], hp: [0, INTEGER_FIELD_MAX] },
  handout: {},
  'session-notes': { session: [1, INTEGER_FIELD_MAX] },
  'quest-log': {},
  'character-sheet': { ac: [0, INTEGER_FIELD_MAX], hp: [0, INTEGER_FIELD_MAX] },
  lore: {},
  encounter: { xp_budget: [0, INTEGER_FIELD_MAX], party_level: [1, INTEGER_FIELD_MAX] },
}

// ── Building blocks ──────────────────────────────────────────────────────────

/** Characters as the server counts them. `'🎲'.length` is 2; this is 1. */
export function codePointLength(value: string): number {
  // Spreading iterates by code point, not by UTF-16 unit.
  return [...value].length
}

/** JSON allows the escape of a lone surrogate; UTF-8, the database and the
 * server do not. (`String.prototype.isWellFormed` says the same, but is ES2024.) */
export function isWellFormedText(value: string): boolean {
  for (const character of value) {
    const code = character.codePointAt(0) ?? 0
    if (code >= 0xd800 && code <= 0xdfff) return false
  }
  return true
}

const WELL_FORMED = { message: 'must be well-formed Unicode text' }

/** What `String.prototype.trim` removes, by code point, so that the server can
 * trim exactly the same set (`trim` in workbench_contracts.py): ASCII whitespace,
 * the Unicode space separators, the line and paragraph separators and the byte
 * order mark. Python's `strip()` would also take NEL and the ASCII separators,
 * and leave the mark — and then one side finds a brief empty that the other
 * finds two characters long. */
const TRIMMED = new Set<number>([
  0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x20, 0xa0, 0x1680,
  0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200a,
  0x2028, 0x2029, 0x202f, 0x205f, 0x3000, 0xfeff,
])

/** Trim as the server does. Every character in the set is one UTF-16 unit. */
export function trimWire(value: string): string {
  let start = 0
  let end = value.length
  while (start < end && TRIMMED.has(value.charCodeAt(start))) start += 1
  while (end > start && TRIMMED.has(value.charCodeAt(end - 1))) end -= 1
  return value.slice(start, end)
}

/** A well-formed string bounded in code points, so both sides agree on "2,000 characters". */
function text(min: number, max: number) {
  return z
    .string()
    .refine(isWellFormedText, WELL_FORMED)
    .refine(
      (value) => {
        const length = codePointLength(value)
        return length >= min && length <= max
      },
      { message: `must be ${min} to ${max} characters` },
    )
}

/** Opaque, fragment-safe and log-safe. Conversation ids are UUIDs today and fit. */
const OpaqueIdSchema = z.string().regex(/^[A-Za-z0-9_-]{1,64}$/)
/** Client-minted, and an invocation's idempotency key (RAIL-18). */
export const InvocationIdSchema = z.string().regex(/^[A-Za-z0-9_-]{16,64}$/)
/** One grammar for every timestamp (CANVAS-27): seconds, at most microseconds, and
 * `Z` or a `+HH:MM` offset. The server carries the same pattern; `z.iso.datetime`
 * then checks that the moment exists. Formatting for people is the client's job. */
const ISO_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/
export const TimestampSchema = z.iso.datetime({ offset: true }).regex(ISO_TIMESTAMP)
/** Opaque, and base64url because a cursor may ride in a query string. */
const CursorSchema = z.string().regex(/^[A-Za-z0-9_-]{1,512}$/)
/** Client-minted idempotency key of a mutation that has no invocation. */
const CommandIdSchema = z.string().regex(/^[A-Za-z0-9_-]{16,64}$/)
/** Decision CANVAS-19: a field is a top-level key of a type's data — one flat,
 * snake_case namespace, and the unit of concurrency, change lists, field scopes
 * and reveal masks. There are no paths into a field. */
const FieldKeySchema = z.string().regex(/^[a-z][a-z0-9_]{0,39}$/)
/** Decision CANVAS-34: the concurrency token, never a history version. */
const WriteRevisionSchema = z.number().int().min(1).max(WRITE_REVISION_MAX)
const VersionNumberSchema = z.number().int().min(1).max(VERSION_NUMBER_MAX)

/** CR, LF and the Unicode line and paragraph separators — by code point, so that
 * no invisible character ever sits in this file. */
const LINE_BREAKS = [0x0a, 0x0d, 0x2028, 0x2029].map((code) => String.fromCharCode(code))

/** One line of text, bounded in code points. */
function oneLine(min: number, max: number) {
  return text(min, max).refine((value) => !LINE_BREAKS.some((mark) => value.includes(mark)), {
    message: 'must be a single line',
  })
}

/** The code points stored text refuses, as inclusive ranges, each with the class
 * a refusal names. Numbers, so that no invisible character ever sits in this
 * file. `REFUSED_TEXT_CODE_POINTS` in `service/workbench_contracts.py` is the same
 * table, and both suites pin it to one literal list. */
const REFUSED_TEXT_RANGES: readonly (readonly [number, number, string])[] = [
  [0x0000, 0x0008, 'a control character'],
  [0x000b, 0x000c, 'a control character'],
  [0x000e, 0x001f, 'a control character'],
  [0x007f, 0x009f, 'a control character'],
  [0x061c, 0x061c, 'a bidirectional control character'],
  [0x200e, 0x200f, 'a bidirectional control character'],
  [0x202a, 0x202e, 'a bidirectional control character'],
  [0x2066, 0x2069, 'a bidirectional control character'],
  [0xfeff, 0xfeff, 'a byte order mark'],
]
const REFUSED_TEXT_CLASS = new Map<number, string>(
  REFUSED_TEXT_RANGES.flatMap(([low, high, what]) =>
    Array.from({ length: high - low + 1 }, (_, offset): [number, string] => [low + offset, what]),
  ),
)

/** Lead ruling of 2026-09-21 on bead 1kg.5.7.2: what stored text refuses — NUL
 * and the other C0 and C1 controls, DEL, the whole Bidi_Control set and the byte
 * order mark. The refused set is the set that changes what a reader SEES relative
 * to what is stored. Tab is allowed; line feed and carriage return are allowed
 * wherever a line break already is (`oneLine` still refuses them); U+200C, U+200D
 * and U+FE0F are allowed, because real names and emoji sequences need them. */
export const REFUSED_TEXT_CODE_POINTS: ReadonlySet<number> = new Set(REFUSED_TEXT_CLASS.keys())

/** The class of the first refused code point in `value`, or null. */
function refusedTextClass(value: string): string | null {
  for (const character of value) {
    const what = REFUSED_TEXT_CLASS.get(character.codePointAt(0) ?? 0)
    if (what !== undefined) return what
  }
  return null
}

/**
 * Whether `value` holds no code point in `REFUSED_TEXT_CODE_POINTS` — the twin of
 * `check_plain_text` in `service/workbench_contracts.py`.
 *
 * Why it exists: PostgreSQL's `text` and `jsonb` refuse U+0000, so an unrefused
 * NUL is a failure to STORE — a 500 — rather than an answer the GM can act on;
 * and a bidirectional override makes displayed text differ from its logical
 * order, a spoofing vector in names a GM trusts. The refusal names the class,
 * never the value (X-7); the issue's path names the field.
 *
 * The one shared rule. It covers the document field kinds and the reveal family's
 * projection text (1kg.5.7.2) and, since bead `5mj`, every other stored text a
 * client sends: a brief, an edit instruction, a search, alt text, a cue's title
 * and a version's summary. The server applies the same rule to `/chat`'s prompt
 * and to a participant's alias (bead `ysj`). Folding characters out of a
 * comparison key is the server's `alias_key`, not this function's — this one only
 * accepts or refuses. A lone surrogate stays `isWellFormedText`'s to refuse.
 */
export function isPlainText(value: string): boolean {
  return refusedTextClass(value) === null
}

function refusePlainText(value: string, ctx: z.RefinementCtx): void {
  const what = refusedTextClass(value)
  if (what !== null) ctx.addIssue({ code: 'custom', message: `must not contain ${what}` })
}

/** `text(min, max)` with `isPlainText`: a document field's own text. `text()`
 * itself is shared with responses that read back what was never submitted — an
 * assistant's answer, a label — so it is wrapped, never changed. */
export function plainText(min: number, max: number) {
  return text(min, max).superRefine(refusePlainText)
}

/** `oneLine(min, max)` with `isPlainText`: alt text, a cue's title and a
 * version's summary as well as a document's one-line fields (bead `5mj`). */
export function plainOneLine(min: number, max: number) {
  return oneLine(min, max).superRefine(refusePlainText)
}

/** `isPlainText` for a value stored TRIMMED — a brief, an edit instruction and a
 * search (bead `5mj`): the rule reads what is stored, so a mark `trimWire` removes
 * is never stored and one inside is refused, exactly as the server checks it. */
function refuseTrimmedPlainText(value: string, ctx: z.RefinementCtx): void {
  refusePlainText(trimWire(value), ctx)
}

const ToolIdSchema = z.enum(TOOL_IDS)

// ── Errors ───────────────────────────────────────────────────────────────────

/** What moved, for a document write that lost a race (CANVAS-19, CANVAS-20). It
 * names the fields and the revision to rebase on and never carries their text:
 * an error body is where logs and traces look (X-7). The client reads the latest
 * values through the document endpoint, then offers Keep mine / Use latest. */
const ConflictInfoSchema = z.object({
  write_revision: WriteRevisionSchema,
  fields: z.array(FieldKeySchema).min(1).max(MAX_CHANGED_FIELDS),
})
export type ConflictInfo = z.infer<typeof ConflictInfoSchema>

export const ErrorInfoSchema = z.object({
  // Any well-formed code: a newer server may know more than this client does.
  code: z.string().regex(/^[a-z][a-z_]{1,39}$/),
  message: text(1, ERROR_MESSAGE_MAX_CHARS),
  retryable: z.boolean(),
  field: text(1, ERROR_FIELD_MAX_CHARS).nullish(),
  retry_after_s: z.number().int().min(0).max(ERROR_RETRY_AFTER_MAX_S).nullish(),
  in_flight: z.array(InvocationIdSchema).max(ERROR_IN_FLIGHT_MAX_ITEMS).nullish(),
  /** Only for `conflict` on a document write or an AI edit. */
  conflict: ConflictInfoSchema.nullish(),
  /** The mask keys at fault, for a 422 answering a reveal (1kg.1.6). **Keys only,
   * never their text** (X-7): an error body is where logs and traces look, and
   * the key shape makes prose unrepresentable. Additive, so no version bump. */
  keys: z.array(FieldKeySchema).min(1).max(MAX_CHANGED_FIELDS).nullish(),
})
export type ErrorInfo = z.infer<typeof ErrorInfoSchema>

/** The Workbench error envelope. It keeps FastAPI's `detail` key. */
export const ErrorBodySchema = z.object({ detail: ErrorInfoSchema })

// ── Tool invocation ──────────────────────────────────────────────────────────

/** Decisions RAIL-5 to RAIL-9. Strict: the client builds this, so a stray key is
 * a client bug — and there is no free-form `context` (RAIL-7). */
export const ToolInvocationRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      invocation_id: InvocationIdSchema,
      tool_id: ToolIdSchema,
      brief: z.string().refine(isWellFormedText, WELL_FORMED).superRefine(refuseTrimmedPlainText),
      campaign_id: OpaqueIdSchema,
      conversation_id: OpaqueIdSchema,
      source_entry_id: OpaqueIdSchema.nullish(),
    })
    .refine((request) => codePointLength(trimWire(request.brief)) <= BRIEF_MAX_CHARS, {
      path: ['brief'],
      message: `a brief can be at most ${BRIEF_MAX_CHARS} characters`,
    })
    .refine((request) => trimWire(request.brief) !== '' || BRIEF_POLICY[request.tool_id] === 'optional', {
      path: ['brief'],
      message: 'this tool needs a brief',
    }),
)
export type ToolInvocationRequest = z.infer<typeof ToolInvocationRequestSchema>

/** Decision RAIL-8: a suggestion arms the composer; it never runs. */
export const ToolSuggestionSchema = z.object({
  tool_id: ToolIdSchema,
  label: text(1, SUGGESTION_LABEL_MAX_CHARS),
  icon: z.string().regex(/^[a-z0-9_]{1,40}$/).nullish(),
  brief: text(1, SUGGESTION_BRIEF_MAX_CHARS).nullish(),
})
export type ToolSuggestion = z.infer<typeof ToolSuggestionSchema>

/** Enough to link and title a document, and nothing of its body. */
export const DocumentLinkSchema = z
  .object({
    document_id: OpaqueIdSchema,
    type: z.enum(DOCUMENT_TYPE_IDS),
    title: text(1, DOCUMENT_LINK_TITLE_MAX_CHARS),
    library_category: z.enum(LIBRARY_CATEGORIES),
  })
  .refine((link) => DOC_TYPE_LIBRARY_CATEGORY[link.type] === link.library_category, {
    path: ['library_category'],
    message: 'the category does not belong to the document type',
  })
export type DocumentLink = z.infer<typeof DocumentLinkSchema>

const assetRefShape = {
  asset_id: OpaqueIdSchema,
  media_type: z.literal('image'),
  alt: text(1, ALT_MAX_CHARS),
  width: z.number().int().min(1).max(ASSET_REF_MAX_SIDE).nullish(),
  height: z.number().int().min(1).max(ASSET_REF_MAX_SIDE).nullish(),
}

/** No URL, ever (X-10): the client builds a same-origin URL from the id. */
export const AssetRefSchema = z.object(assetRefShape)
export type AssetRef = z.infer<typeof AssetRefSchema>
/** In a request the client builds the reference, so a stray key — a URL — is an error. */
const StrictAssetRefSchema = z.strictObject(assetRefShape)

const StatBlockCardSchema = z.object({
  card_kind: z.literal('stat_block'),
  // The existing /chat stat-block contract, reused rather than re-declared.
  stat_block: StatBlockContentSchema,
})

// Plain text only (X-10, SEC-33): a card renders as text nodes, never as
// Markdown. Both shapes refuse the stored-text code points and a value the
// contract's trim empties, exactly as the server's `_card_line`/`_card_text`.
const NOT_BLANK = { message: 'must not be blank' }
const cardLine = (max: number) => plainOneLine(1, max).refine((value) => trimWire(value) !== '', NOT_BLANK)
const cardText = (max: number) => plainText(1, max).refine((value) => trimWire(value) !== '', NOT_BLANK)

const LootContentSchema = z.object({
  title: cardLine(CARD_TITLE_MAX_CHARS),
  items: z
    .array(
      z.object({
        name: cardLine(CARD_TITLE_MAX_CHARS),
        quantity: z.number().int().min(1).max(LOOT_QUANTITY_MAX).nullish(),
        value: cardLine(LOOT_VALUE_MAX_CHARS).nullish(),
        note: cardText(LOOT_NOTE_MAX_CHARS).nullish(),
      }),
    )
    .min(1)
    .max(LOOT_MAX_ITEMS),
})
export type LootContent = z.infer<typeof LootContentSchema>

const NamesContentSchema = z.object({
  title: cardLine(CARD_TITLE_MAX_CHARS),
  entries: z
    .array(z.object({ name: cardLine(NAME_MAX_CHARS), note: cardLine(NAME_NOTE_MAX_CHARS).nullish() }))
    .min(1)
    .max(NAMES_MAX_ENTRIES),
})
export type NamesContent = z.infer<typeof NamesContentSchema>

const HooksContentSchema = z.object({
  title: cardLine(CARD_TITLE_MAX_CHARS),
  entries: z
    .array(z.object({ title: cardLine(HOOK_TITLE_MAX_CHARS), text: cardText(HOOK_TEXT_MAX_CHARS) }))
    .min(1)
    .max(HOOKS_MAX_ENTRIES),
})
export type HooksContent = z.infer<typeof HooksContentSchema>

/** `n` is a passage the server retrieved; the model never supplies a source (I-5).
 * `n` strictly increases, and every inline `[k]` in the answer is some `n`, so a
 * card never shows a marker that points nowhere. */
const RulesContentSchema = z
  .object({
    title: cardLine(CARD_TITLE_MAX_CHARS),
    answer: cardText(RULES_ANSWER_MAX_CHARS),
    citations: z
      .array(z.object({ n: z.number().int().min(1).max(RULES_MAX_CITATIONS), source: SourceSchema }))
      .min(1)
      .max(RULES_MAX_CITATIONS),
  })
  .refine((rules) => rules.citations.every((citation, i) => i === 0 || citation.n > rules.citations[i - 1].n), {
    path: ['citations'],
    message: 'citation numbers must strictly increase',
  })
  .refine(
    (rules) => {
      const cited = new Set(rules.citations.map((citation) => citation.n))
      return [...rules.answer.matchAll(RULES_MARKER)].every((marker) => cited.has(Number(marker[1])))
    },
    { path: ['answer'], message: 'every citation marker in the answer must name a citation' },
  )
export type RulesContent = z.infer<typeof RulesContentSchema>

const CardContentSchema = z.discriminatedUnion('card_kind', [
  StatBlockCardSchema,
  z.object({ card_kind: z.literal('loot'), loot: LootContentSchema }),
  z.object({ card_kind: z.literal('names'), names: NamesContentSchema }),
  z.object({ card_kind: z.literal('rules'), rules: RulesContentSchema }),
  z.object({ card_kind: z.literal('hooks'), hooks: HooksContentSchema }),
])
export type CardContent = z.infer<typeof CardContentSchema>

const resultBase = {
  tool_id: ToolIdSchema,
  prose: text(0, PROSE_MAX_CHARS),
  suggestions: z.array(ToolSuggestionSchema).max(MAX_SUGGESTIONS),
}

const CardResultSchema = z
  .object({ result_kind: z.literal('card'), ...resultBase, card: CardContentSchema })
  .refine((result) => TOOL_RESULT_KIND[result.tool_id] === 'card', {
    path: ['result_kind'],
    message: 'this tool does not produce a card',
  })
  .refine((result) => TOOL_CARD_KIND[result.tool_id] === result.card.card_kind, {
    path: ['card', 'card_kind'],
    message: 'this tool has no card of that kind',
  })

const DocumentResultSchema = z
  .object({ result_kind: z.literal('document'), ...resultBase, document: DocumentLinkSchema })
  .refine((result) => TOOL_RESULT_KIND[result.tool_id] === 'document', {
    path: ['result_kind'],
    message: 'this tool does not produce a document',
  })
  .refine((result) => TOOL_CREATES_DOC_TYPE[result.tool_id] === result.document.type, {
    path: ['document', 'type'],
    message: 'this tool creates a different document type',
  })

const MediaResultSchema = z
  .object({ result_kind: z.literal('media'), ...resultBase, asset: AssetRefSchema })
  .refine((result) => TOOL_RESULT_KIND[result.tool_id] === 'media', {
    path: ['result_kind'],
    message: 'this tool does not produce media',
  })

/** "Size decides placement": the discriminator is the routing rule. */
export const ToolResultSchema = z.discriminatedUnion('result_kind', [
  CardResultSchema,
  DocumentResultSchema,
  MediaResultSchema,
])
export type ToolResult = z.infer<typeof ToolResultSchema>

const PAYLOAD_FOR_STATUS: Record<InvocationStatus, { result: boolean; error: boolean }> = {
  working: { result: false, error: false },
  done: { result: true, error: false },
  failed: { result: false, error: true },
  cancelled: { result: false, error: false },
}

/** The status resource behind a lane (RAIL-15 to RAIL-27). */
export const ToolInvocationSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    invocation_id: InvocationIdSchema,
    entry_id: OpaqueIdSchema.nullish(),
    tool_id: ToolIdSchema,
    status: z.enum(INVOCATION_STATUSES),
    attempt: z.number().int().min(1).max(INVOCATION_ATTEMPT_MAX),
    /** With `status: 'done'` this is "finished before it could be cancelled" (RAIL-23). */
    cancel_requested: z.boolean(),
    created_at: TimestampSchema,
    updated_at: TimestampSchema,
    result: ToolResultSchema.nullable(),
    error: ErrorInfoSchema.nullable(),
  })
  .refine(
    (invocation) => {
      const wanted = PAYLOAD_FOR_STATUS[invocation.status]
      return (invocation.result !== null) === wanted.result && (invocation.error !== null) === wanted.error
    },
    { path: ['status'], message: 'status and payload disagree' },
  )
  .refine((invocation) => invocation.result === null || invocation.result.tool_id === invocation.tool_id, {
    path: ['result', 'tool_id'],
    message: 'the result belongs to another tool',
  })
export type ToolInvocation = z.infer<typeof ToolInvocationSchema>

// ── Documents ────────────────────────────────────────────────────────────────
// A document's `data` is flat: one value per field key. Values are bare JSON;
// what each key must hold is the type's definition (DOC_TYPE_FIELDS). The server
// rejects a key the type does not declare. This client strips one instead, which
// is what lets a type gain fields without a version bump — except in a request,
// which the client builds itself, so there a stray key is a bug.

/** The six 5e ability scores. Decision CANVAS-19: the block is ONE field, so
 * the structure lives inside one flat key and nothing addresses into it. */
export const ABILITY_KEYS = ['str', 'dex', 'con', 'int', 'wis', 'cha'] as const
/** One spelling of "no score" (requirement 7e): a score that is not known is a
 * key left OUT, never `{ str: null }`. The whole block still clears to `null`,
 * and `{}` is a block with no score in it yet. */
const abilityScore = z.number().int().min(ABILITY_SCORE_MIN).max(ABILITY_SCORE_MAX)
const abilitiesShape = Object.fromEntries(ABILITY_KEYS.map((key) => [key, abilityScore.optional()]))
const AbilitiesSchema = z.object(abilitiesShape)
const StrictAbilitiesSchema = z.strictObject(abilitiesShape)
export type Abilities = z.infer<typeof AbilitiesSchema>

/** One named block of a stat block or a quest log. Plain text on both (X-10).
 * The name is what a renderer shows as its heading, so it cannot be blank — by
 * the contract's own trim, exactly as a document's name. */
const entryShape = {
  name: plainOneLine(1, TEXT_FIELD_MAX_CHARS).refine((value) => trimWire(value) !== '', {
    message: 'an entry has a name, and it cannot be blank',
  }),
  text: plainText(0, LIST_ITEM_MAX_CHARS),
}
const EntrySchema = z.object(entryShape)
const StrictEntrySchema = z.strictObject(entryShape)
export type Entry = z.infer<typeof EntrySchema>

export type FieldValue = string | string[] | AssetRef | number | Abilities | Entry[] | null
export type DocumentFields = Record<string, FieldValue>

/** Text and prose clear to `''`, the lists to `[]`, and an asset, an integer and
 * an ability block to `null`.
 *
 * `strict` is the same split `asset` already makes: a request the client builds
 * refuses an unknown sub-key, a response it reads strips one, so a type can gain
 * structure without a version bump. The server rejects it either way. */
function fieldValueSchema(kind: FieldKind, strict: boolean): ZodType<FieldValue> {
  switch (kind) {
    case 'text':
      return plainOneLine(0, TEXT_FIELD_MAX_CHARS)
    case 'prose':
      return plainText(0, PROSE_FIELD_MAX_CHARS)
    case 'text_list':
      return z.array(plainText(1, LIST_ITEM_MAX_CHARS)).max(LIST_FIELD_MAX_ITEMS)
    case 'asset':
      return (strict ? StrictAssetRefSchema : AssetRefSchema).nullable()
    case 'integer':
      return z.number().int().min(INTEGER_FIELD_MIN).max(INTEGER_FIELD_MAX).nullable()
    case 'abilities':
      return (strict ? StrictAbilitiesSchema : AbilitiesSchema).nullable()
    case 'entry_list':
      return z.array(strict ? StrictEntrySchema : EntrySchema).max(LIST_FIELD_MAX_ITEMS)
  }
}

interface TypedFields {
  type: DocumentTypeId
  type_version: number
}

/** EMPTY per kind, defined once and the same on both sides — it is the other
 * half of what `required` means. The kinds table of the wire contract is the
 * same fact read the other way round: what a field clears TO. */
function isEmptyValue(kind: FieldKind, value: FieldValue): boolean {
  if (kind === 'text' || kind === 'prose') return trimWire(value as string) === ''
  if (kind === 'text_list' || kind === 'entry_list') return (value as unknown[]).length === 0
  // `asset`, `integer` and `abilities` all clear to null.
  return value === null
}

/**
 * Check field values against a type's definition, failing closed, and return
 * only what this client understands. `whole` is a complete document, which must
 * have a name; otherwise the fields are a patch. Lookups use `Object.hasOwn`: a
 * key named `constructor` or `__proto__` must read as "not declared", not find
 * something on a prototype.
 *
 * `required` is decision LIB-12 as a switch, and lead ruling 5.7#1 scopes it:
 * "nothing is STORED until they are given" is about storing, so the two REQUEST
 * schemas enforce `REQUIRED_FIELDS` and the two RESPONSE schemas do not. A
 * response that refused a stat block whose `hp` a data defect lost would show
 * the GM the "made by a newer version of Aetheril" placeholder for their own
 * document — the mirror of the hazard a tolerant read exists to remove.
 *
 * The name check is NOT part of that switch. Every document has a name from the
 * moment it exists, so it is checked on every path, read included.
 */
function readFields(
  typed: TypedFields,
  raw: Record<string, unknown>,
  at: string,
  options: { whole: boolean; strict: boolean; required: boolean },
  ctx: z.RefinementCtx,
): DocumentFields {
  if (typed.type_version !== DOC_TYPE_VERSION[typed.type]) {
    ctx.addIssue({ code: 'custom', path: ['type_version'], message: 'unknown version of the field definitions for this type' })
  }
  const declared = { ...COMMON_FIELDS, ...DOC_TYPE_FIELDS[typed.type] }
  const bounds = INTEGER_FIELD_BOUNDS[typed.type]
  const fields: DocumentFields = {}
  for (const [key, value] of Object.entries(raw)) {
    if (!Object.hasOwn(declared, key)) {
      if (options.strict) ctx.addIssue({ code: 'custom', path: [at, key], message: 'this type does not declare that field' })
      continue
    }
    const parsed = fieldValueSchema(declared[key], options.strict).safeParse(value)
    if (!parsed.success) {
      for (const issue of parsed.error.issues) ctx.addIssue({ code: 'custom', path: [at, key, ...issue.path], message: issue.message })
      continue
    }
    fields[key] = parsed.data
    // After the kind's own range, never instead of it: the kind says what an
    // integer is at all, the field says what this use of one may mean.
    const range = Object.hasOwn(bounds, key) ? bounds[key] : undefined
    if (range !== undefined && typeof parsed.data === 'number' && (parsed.data < range[0] || parsed.data > range[1])) {
      ctx.addIssue({ code: 'custom', path: [at, key], message: `a ${typed.type} takes ${range[0]} to ${range[1]} here` })
    }
  }
  const name = Object.hasOwn(fields, 'name') ? fields.name : undefined
  if ((options.whole && name === undefined) || (typeof name === 'string' && trimWire(name) === '')) {
    ctx.addIssue({ code: 'custom', path: [at, 'name'], message: 'a document has a name, and it cannot be blank' })
  }
  if (options.required) {
    for (const key of REQUIRED_FIELDS[typed.type]) {
      if (!Object.hasOwn(fields, key)) {
        if (options.whole) {
          ctx.addIssue({ code: 'custom', path: [at, key], message: `a ${typed.type} requires ${key}, and it cannot be empty` })
        }
        continue
      }
      if (isEmptyValue(declared[key], fields[key])) {
        ctx.addIssue({ code: 'custom', path: [at, key], message: `a ${typed.type} requires ${key}, and it cannot be empty` })
      }
    }
  }
  return fields
}

const typedShape = {
  type: z.enum(DOCUMENT_TYPE_IDS),
  type_version: z.number().int().min(1).max(DOCUMENT_TYPE_VERSION_MAX),
}
const rawFields = z.record(z.string(), z.unknown())

/** The path of the first own key named `__proto__` anywhere in a value. */
function protoKeyPath(value: unknown, path: PropertyKey[] = [], depth = 0): PropertyKey[] | null {
  if (depth > 32) return null
  if (Array.isArray(value)) {
    for (const [index, item] of value.entries()) {
      const found = protoKeyPath(item, [...path, index], depth + 1)
      if (found) return found
    }
    return null
  }
  if (!isRecord(value)) return null
  if (Object.hasOwn(value, '__proto__')) return [...path, '__proto__']
  for (const [key, item] of Object.entries(value)) {
    const found = protoKeyPath(item, [...path, key], depth + 1)
    if (found) return found
  }
  return null
}

/** For a request. `JSON.parse` makes `__proto__` an ordinary own key, which Zod's
 * object and record parsers leave out rather than read — so a stray key the
 * server refuses as undeclared would otherwise vanish on the client instead of
 * failing here, where the client can still say what was wrong. */
function refusingProtoKeys<T extends ZodType>(schema: T) {
  return z.preprocess((input, ctx) => {
    const path = protoKeyPath(input)
    if (path) ctx.addIssue({ code: 'custom', path, message: 'a key named __proto__ is never a field' })
    return input
  }, schema)
}

/** One row of a document's history (CANVAS-27). The handoff's `label` and display
 * `time` are not on the wire; this client derives both. */
export const DocumentVersionSchema = z
  .object({
    number: VersionNumberSchema,
    author: z.enum(AUTHORS),
    summary: plainOneLine(0, TEXT_FIELD_MAX_CHARS),
    created_at: TimestampSchema,
    /** CANVAS-34: only a sealed version may be pinned by a reveal or exported. */
    sealed: z.boolean(),
    /** Against the version before it. It survives the gold wash (CANVAS-29). */
    changed_fields: z.array(FieldKeySchema).max(MAX_CHANGED_FIELDS),
    /** CANVAS-26: a restore appends a version equal to an earlier one. */
    restored_from: VersionNumberSchema.nullable(),
  })
  .refine((version) => version.restored_from === null || version.restored_from < version.number, {
    path: ['restored_from'],
    message: 'a version can only be restored from an earlier one',
  })
export type DocumentVersion = z.infer<typeof DocumentVersionSchema>

const BibliographicReferenceSchema = z.strictObject({
  n: z.number().int().min(1).max(RULES_MAX_CITATIONS),
  book: cardLine(CARD_TITLE_MAX_CHARS),
  chapter: cardLine(CARD_TITLE_MAX_CHARS).nullable(),
  section: cardLine(CARD_TITLE_MAX_CHARS).nullable(),
  page: z.number().int().min(0).max(BIBLIOGRAPHIC_PAGE_MAX).nullable(),
})

const bibliography = z.array(BibliographicReferenceSchema).min(1).max(RULES_MAX_CITATIONS)
  .refine((items) => items.every((item, i) => i === 0 || items[i - 1].n < item.n),
    'bibliography numbers must strictly increase')
  .nullish()

function bibliographyFitsDocument(doc: { type: DocumentTypeId; bibliography?: z.infer<typeof bibliography> }) {
  return doc.type === 'lore' || doc.bibliography == null
}

/** The GM-side read of a document, and the answer to every document write. It
 * carries its current version only, and nothing about reveal (CANVAS-33). */
export const DocumentSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    document_id: OpaqueIdSchema,
    campaign_id: OpaqueIdSchema,
    ...typedShape,
    data: rawFields,
    bibliography,
    write_revision: WriteRevisionSchema,
    version: DocumentVersionSchema,
    /** Decision LIB-16. */
    archived: z.boolean(),
    created_at: TimestampSchema,
    updated_at: TimestampSchema,
  })
  .refine(bibliographyFitsDocument, 'only Lore can have a bibliography')
  .transform((doc, ctx) => ({ ...doc, data: readFields(doc, doc.data, 'data', { whole: true, strict: false, required: false }, ctx) }))
export type Document = z.infer<typeof DocumentSchema>

/** The content of one version. A read of history, so it has no write revision. */
export const DocumentVersionSnapshotSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    document_id: OpaqueIdSchema,
    ...typedShape,
    version: DocumentVersionSchema,
    data: rawFields,
    bibliography,
  })
  .refine(bibliographyFitsDocument, 'only Lore can have a bibliography')
  .transform((doc, ctx) => ({ ...doc, data: readFields(doc, doc.data, 'data', { whole: true, strict: false, required: false }, ctx) }))
export type DocumentVersionSnapshot = z.infer<typeof DocumentVersionSnapshotSchema>

/** Newest first (CANVAS-27). */
export const DocumentHistoryPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  document_id: OpaqueIdSchema,
  items: z.array(DocumentVersionSchema).max(HISTORY_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type DocumentHistoryPage = z.infer<typeof DocumentHistoryPageSchema>

/** CANVAS-10: one autosave. The author is always the GM and is never the client's
 * to state. Answered with a Document, or a 409 whose `conflict` names what moved. */
export const FieldPatchRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      ...typedShape,
      base_write_revision: WriteRevisionSchema,
      fields: rawFields,
    })
    .refine((patch) => Object.keys(patch.fields).length >= 1 && Object.keys(patch.fields).length <= MAX_CHANGED_FIELDS, {
      path: ['fields'],
      message: 'a patch touches at least one field',
    })
    .transform((patch, ctx) => ({ ...patch, fields: readFields(patch, patch.fields, 'fields', { whole: false, strict: true, required: true }, ctx) })),
)
export type FieldPatchRequest = z.infer<typeof FieldPatchRequestSchema>

/** LIB-12: New in a library category. `command_id` makes a retry open the
 * document already made instead of making a second one. */
export const DocumentCreateRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      command_id: CommandIdSchema,
      campaign_id: OpaqueIdSchema,
      ...typedShape,
      data: rawFields,
    })
    .transform((request, ctx) => ({ ...request, data: readFields(request, request.data, 'data', { whole: true, strict: true, required: true }, ctx) })),
)
export type DocumentCreateRequest = z.infer<typeof DocumentCreateRequestSchema>

/** CANVAS-26. Additive, so it needs no base revision, and naturally idempotent. */
export const RestoreRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    version_number: VersionNumberSchema,
  }),
)
export type RestoreRequest = z.infer<typeof RestoreRequestSchema>

export const BibliographyAttachRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    conversation_id: OpaqueIdSchema,
    entry_id: OpaqueIdSchema,
    base_write_revision: WriteRevisionSchema,
  }),
)

// ── AI edits ─────────────────────────────────────────────────────────────────

const documentScopeShape = { kind: z.literal('document') }
const fieldScopeShape = { kind: z.literal('field'), field: FieldKeySchema }
/** What the thread keeps of a selection: which field, never the text (EXPORT-12). */
const selectionSummaryShape = { kind: z.literal('selection'), field: FieldKeySchema }
/** A span of one field in CODE POINTS — not UTF-16 units, so convert before
 * sending — with the exact text the GM saw. The server refuses a span that no
 * longer matches before any provider work (1kg.5.5). */
const selectionScopeShape = {
  ...selectionSummaryShape,
  start: z.number().int().min(0).max(PROSE_FIELD_MAX_CHARS),
  end: z.number().int().min(1).max(PROSE_FIELD_MAX_CHARS),
  text: text(1, PROSE_FIELD_MAX_CHARS),
}

const EditScopeSchema = z.discriminatedUnion('kind', [
  z.strictObject(documentScopeShape),
  z.strictObject(fieldScopeShape),
  z.strictObject(selectionScopeShape).refine((scope) => scope.end - scope.start === codePointLength(scope.text), {
    path: ['text'],
    message: 'the selected text is not as long as its span',
  }),
])
export type EditScope = z.infer<typeof EditScopeSchema>

const EditScopeSummarySchema = z.discriminatedUnion('kind', [
  z.object(documentScopeShape),
  z.object(fieldScopeShape),
  z.object(selectionSummaryShape),
])

/** RAIL-6: an instruction shares the brief's bound, counted after trimming. */
const instructionText = z
  .string()
  .refine(isWellFormedText, WELL_FORMED)
  .refine(
    (value) => {
      const length = codePointLength(trimWire(value))
      return length >= 1 && length <= BRIEF_MAX_CHARS
    },
    { message: `an instruction is 1 to ${BRIEF_MAX_CHARS} characters` },
  )
  .superRefine(refuseTrimmedPlainText)
const textInstructionShape = { kind: z.literal('text'), text: instructionText }
const actionInstructionShape = { kind: z.literal('action'), action: z.enum(EDIT_ACTIONS) }

const StrictEditInstructionSchema = z.discriminatedUnion('kind', [
  z.strictObject(textInstructionShape),
  z.strictObject(actionInstructionShape),
])
const EditInstructionSchema = z.discriminatedUnion('kind', [z.object(textInstructionShape), z.object(actionInstructionShape)])
export type EditInstruction = z.infer<typeof EditInstructionSchema>

/** CANVAS-23: this is what stops a one-line fix rewriting the dossier. */
const actionNeedsSelection = {
  check: (edit: { scope: { kind: string }; instruction: { kind: string } }) =>
    edit.instruction.kind !== 'action' || edit.scope.kind === 'selection',
  issue: { path: ['instruction', 'action'], message: 'a SelectionBar action is scoped to a selection' },
}

/** CANVAS-21 to CANVAS-25. The same lifecycle and cap as a tool (X-5). */
export const EditRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      invocation_id: InvocationIdSchema,
      campaign_id: OpaqueIdSchema,
      conversation_id: OpaqueIdSchema,
      document_id: OpaqueIdSchema,
      base_write_revision: WriteRevisionSchema,
      scope: EditScopeSchema,
      instruction: StrictEditInstructionSchema,
    })
    .refine(actionNeedsSelection.check, actionNeedsSelection.issue),
)
export type EditRequest = z.infer<typeof EditRequestSchema>

/** Retry an existing edit, identified by its route and the attempt last shown. */
export const EditRetryRequestSchema = refusingProtoKeys(z.strictObject({
  schema_version: z.literal(CONTRACT_VERSION),
  conversation_id: OpaqueIdSchema,
  attempt: z.number().int().min(1).max(INVOCATION_ATTEMPT_MAX),
}))

const editResultBase = {
  prose: text(0, PROSE_MAX_CHARS),
  suggestions: z.array(ToolSuggestionSchema).max(MAX_SUGGESTIONS),
}

/** A conflict is a FAILED invocation, not an outcome. */
const EditResultSchema = z.discriminatedUnion('outcome', [
  z.object({
    outcome: z.literal('changed'),
    ...editResultBase,
    /** The lane's badge reads `EDIT · v<n>` (CANVAS-24). */
    version_number: VersionNumberSchema,
    write_revision: WriteRevisionSchema,
    /** What to wash gold (CANVAS-28). */
    changed_fields: z.array(FieldKeySchema).min(1).max(MAX_CHANGED_FIELDS),
  }),
  /** CANVAS-25: no version is created, so there is none to name. */
  z.object({ outcome: z.literal('no_change'), ...editResultBase }),
])
export type EditResult = z.infer<typeof EditResultSchema>

/** The status resource behind an edit lane. It never carries the document. */
export const EditInvocationSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    invocation_id: InvocationIdSchema,
    document_id: OpaqueIdSchema,
    status: z.enum(INVOCATION_STATUSES),
    attempt: z.number().int().min(1).max(INVOCATION_ATTEMPT_MAX),
    cancel_requested: z.boolean(),
    created_at: TimestampSchema,
    updated_at: TimestampSchema,
    result: EditResultSchema.nullable(),
    error: ErrorInfoSchema.nullable(),
  })
  .refine(
    (invocation) => {
      const wanted = PAYLOAD_FOR_STATUS[invocation.status]
      return (invocation.result !== null) === wanted.result && (invocation.error !== null) === wanted.error
    },
    { path: ['status'], message: 'status and payload disagree' },
  )
export type EditInvocation = z.infer<typeof EditInvocationSchema>

// ── Campaign Library ─────────────────────────────────────────────────────────

/** LIB-5: cues are not documents; their listing belongs to the cue family. */
const DocumentCategorySchema = z.enum(LIBRARY_CATEGORIES).refine((category) => category !== 'cues', {
  message: 'cues are not documents',
})

/** LIB-20 to LIB-23. A request BODY even without a search: search text may never
 * travel in a URL (X-7), and one shape is simpler than two. */
export const LibraryQuerySchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      campaign_id: OpaqueIdSchema,
      category: DocumentCategorySchema,
      /** Empty for no search; otherwise 2 to 100 characters after trimming. */
      search: z
        .string()
        .refine(isWellFormedText, WELL_FORMED)
        .refine(
          (value) => {
            const length = codePointLength(trimWire(value))
            return length === 0 || (length >= SEARCH_MIN_CHARS && length <= SEARCH_MAX_CHARS)
          },
          { message: `a search is ${SEARCH_MIN_CHARS} to ${SEARCH_MAX_CHARS} characters` },
        )
        .superRefine(refuseTrimmedPlainText),
      sort: z.enum(LIBRARY_SORTS),
      archived: z.boolean(),
      /** Only in Documents, the one category that holds more than one type (LIB-22). */
      type: z.enum(DOCUMENT_TYPE_IDS).nullish(),
      cursor: CursorSchema.nullish(),
      limit: z.number().int().min(1).max(LIBRARY_PAGE_MAX_ITEMS).nullish(),
    })
    .refine((query) => query.type == null || (query.category === 'documents' && DOC_TYPE_LIBRARY_CATEGORY[query.type] === 'documents'), {
      path: ['type'],
      message: 'only Documents can be filtered by type, and only by a type that lives there',
    }),
)
export type LibraryQuery = z.infer<typeof LibraryQuerySchema>

/** Enough to list, match and open a document, and nothing of its body. */
const LibraryItemSchema = z.object({
  document_id: OpaqueIdSchema,
  type: z.enum(DOCUMENT_TYPE_IDS),
  title: oneLine(1, TEXT_FIELD_MAX_CHARS),
  qualifier: oneLine(0, TEXT_FIELD_MAX_CHARS),
  tags: z.array(text(1, LIST_ITEM_MAX_CHARS)).max(LIST_FIELD_MAX_ITEMS),
  archived: z.boolean(),
  updated_at: TimestampSchema,
})
export type LibraryItem = z.infer<typeof LibraryItemSchema>

/** It echoes the campaign and category it answers, so that a response for a
 * campaign the GM has left is dropped and a stale row never flashes (LIB-25). */
export const LibraryPageSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    campaign_id: OpaqueIdSchema,
    category: DocumentCategorySchema,
    items: z.array(LibraryItemSchema).max(LIBRARY_PAGE_MAX_ITEMS),
    next_cursor: CursorSchema.nullable(),
  })
  .refine((page) => page.items.every((item) => DOC_TYPE_LIBRARY_CATEGORY[item.type] === page.category), {
    path: ['items'],
    message: 'a row does not belong in this category',
  })
export type LibraryPage = z.infer<typeof LibraryPageSchema>

// ── Timeline ─────────────────────────────────────────────────────────────────
// One entry per EXCHANGE: a turn carries its own outcome. A page boundary can
// therefore never separate a prompt from its result (1kg.4.2), results sit
// beneath the turn that asked for them however late they finish (RAIL-16), and
// live chat messages are grouped into the same turns for this timeline.

/** Mirrors service.models.RoutingInfo: which model answered (b8o.2), as a
 * public model id, never an alias. D-9 (au3): the server never sends a
 * provider; the key survives, optional, for rows stored before au3. */
const RoutingInfoSchema = z.object({
  requested: z.string(),
  effective: z.string(),
  provider: z.string().nullish(),
  strategy: z.enum(['auto', 'manual']),
  task_class: z.string().nullish(),
  reason: z.string().nullish(),
  fallback_from: z.string().nullish(),
})

/** Mirrors service.models.SuggestionsRoutingInfo; the same D-9 rule. */
const SuggestionsRoutingInfoSchema = z.object({
  effective: z.string(),
  provider: z.string().nullish(),
  reason: z.string().nullish(),
  fallback_from: z.string().nullish(),
})

/** A complete assistant outcome, built from the existing /chat pieces so that
 * what xiu.5.2 adds to them round-trips here instead of growing a second shape. */
const ChatAnswerSchema = z.object({
  /** Markdown, rendered without remote subresources (X-10). */
  text: text(0, CHAT_TEXT_MAX_CHARS),
  /** `null` is "not recorded" — a row older than the durable timeline. The key
   * is required, so absence can never be mistaken for `true`. */
  answerable: z.boolean().nullable(),
  /** `null` is "not recorded"; the empty list is "recorded, and none". */
  sources: z.array(SourceSchema).max(MAX_SOURCES).nullable(),
  created_at: TimestampSchema,
  suggestions: z.array(SuggestionSchema).max(MAX_SUGGESTIONS).nullish(),
  routing: RoutingInfoSchema.nullish(),
  suggestions_routing: SuggestionsRoutingInfoSchema.nullish(),
  spell_content: SpellContentSchema.nullish(),
  stat_block: StatBlockContentSchema.nullish(),
})
export type ChatAnswer = z.infer<typeof ChatAnswerSchema>

const entryBase = {
  /** Per entry, not only per page: entries are stored one by one. */
  schema_version: z.literal(CONTRACT_VERSION),
  entry_id: OpaqueIdSchema,
  /** When the turn was made. Order is the page's, never re-derived from this. */
  created_at: TimestampSchema,
}

/** A plain message and its answer, in any mode (RAIL-14). */
const ChatEntrySchema = z
  .object({
    ...entryBase,
    entry_kind: z.literal('chat'),
    mode: ChatModeSchema,
    /** `null` only for an old answer whose prompt was never recorded. */
    prompt: text(1, CHAT_TEXT_MAX_CHARS).nullable(),
    /** `null` while the turn has no stored answer: it failed, or is still running. */
    answer: ChatAnswerSchema.nullable(),
  })
  .refine((entry) => entry.prompt !== null || entry.answer !== null, {
    path: ['answer'],
    message: 'a chat entry needs a prompt or an answer',
  })

/** Decision RAIL-9: a tool and a brief, never the slash string. The tool is
 * `invocation.tool_id`, kept in one place so the turn and its lane cannot disagree. */
const ToolEntrySchema = z.object({
  ...entryBase,
  entry_kind: z.literal('tool'),
  /** Bounded on the way back too (RAIL-6); the brief *policy* is not re-judged. */
  brief: text(0, BRIEF_MAX_CHARS),
  /** The entry whose suggestion armed this turn (RAIL-8). */
  source_entry_id: OpaqueIdSchema.nullish(),
  invocation: ToolInvocationSchema,
})

/** An AI edit and its outcome. The GM's words are the turn, as a brief is for a
 * tool; the thread keeps the scope's kind and field, and never the selected text
 * or the document (EXPORT-12). */
const EditEntrySchema = z
  .object({
    ...entryBase,
    entry_kind: z.literal('edit'),
    /** The title as it was when the edit was asked for. */
    document: DocumentLinkSchema,
    scope: EditScopeSummarySchema,
    instruction: EditInstructionSchema,
    invocation: EditInvocationSchema,
  })
  .refine((entry) => entry.document.document_id === entry.invocation.document_id, {
    path: ['invocation', 'document_id'],
    message: 'the edit touched another document than the one the entry links',
  })
  .refine(actionNeedsSelection.check, actionNeedsSelection.issue)

/** The only thing that separates prep from play; `/recap` reads from the latest `start`. */
const SessionDividerEntrySchema = z.object({
  ...entryBase,
  entry_kind: z.literal('session_divider'),
  session_id: OpaqueIdSchema,
  boundary: z.enum(SESSION_BOUNDARIES),
})

/** Stands in for a stored entry the server could not read. It carries nothing of it. */
const OpaqueEntrySchema = z.object({
  ...entryBase,
  entry_kind: z.literal('opaque'),
  reason: z.enum(OPAQUE_REASONS),
})

export const AttachedCueEntrySchema = z.object({
  ...entryBase,
  entry_kind: z.literal('attached_cue'),
  cue_id: OpaqueIdSchema,
})
export type AttachedCueEntry = z.infer<typeof AttachedCueEntrySchema>
export const CueAttachRequestSchema = refusingProtoKeys(z.strictObject({
  schema_version: z.literal(CONTRACT_VERSION),
  conversation_id: OpaqueIdSchema,
}))

const ImageUseSchema = z.enum(['portrait', 'map'])
export type ImageUse = z.infer<typeof ImageUseSchema>
export const ImageAttachRequestSchema = refusingProtoKeys(z.strictObject({
  schema_version: z.literal(CONTRACT_VERSION),
  conversation_id: OpaqueIdSchema,
  use: ImageUseSchema,
}))
export const AttachedImageEntrySchema = z.object({
  ...entryBase,
  entry_kind: z.literal('attached_image'),
  asset_id: OpaqueIdSchema,
  use: ImageUseSchema,
})
export type AttachedImageEntry = z.infer<typeof AttachedImageEntrySchema>

export const TimelineEntrySchema = z.discriminatedUnion('entry_kind', [
  ChatEntrySchema,
  ToolEntrySchema,
  EditEntrySchema,
  SessionDividerEntrySchema,
  OpaqueEntrySchema,
  AttachedCueEntrySchema,
  AttachedImageEntrySchema,
])
export type TimelineEntry = z.infer<typeof TimelineEntrySchema>

const pageEnvelope = {
  schema_version: z.literal(CONTRACT_VERSION),
  conversation_id: OpaqueIdSchema,
  /** Required: the end of the list is `null`, never a missing key. */
  next_cursor: CursorSchema.nullable(),
}

/** The strict page. Items run NEWEST FIRST and `next_cursor` leads to older
 * entries. Components read a page through `parseTimelinePage`, never this. */
export const TimelinePageSchema = z.object({
  ...pageEnvelope,
  items: z.array(TimelineEntrySchema).max(TIMELINE_PAGE_MAX_ITEMS),
})
export type TimelinePage = z.infer<typeof TimelinePageSchema>

// ── Media assets and cues ────────────────────────────────────────────────────
// Bytes travel in two steps (docs/adr/gm-workbench-media-and-realtime.md, MS-3 to
// MS-5): a JSON request creates the asset and reserves its declared size, then
// one raw request — Content-Type the declared type, Content-Length required —
// carries the bytes. The caps are the threat model's (SEC-26).

export const IMAGE_MAX_BYTES = 10_000_000
export const AUDIO_MAX_BYTES = 20_000_000
export const IMAGE_MAX_SIDE = 8192
export const IMAGE_MAX_PIXELS = 25_000_000
export const AMBIENCE_MAX_MS = 600_000
export const ONE_SHOT_MAX_MS = 30_000
export const CUE_TITLE_MAX_CHARS = 200
export const CUE_PAGE_MAX_ITEMS = 50
export const PRESENCE_MAX_PARTICIPANTS = 100
/** The most screens a `TableSession` lists: above SEC-48's per-session bound (four,
 * suggested), so that tuning the bound is not a contract change. */
export const TABLE_SCREENS_MAX = 16

export const ASSET_KINDS = ['image', 'audio'] as const
export type AssetKind = (typeof ASSET_KINDS)[number]
/** ADR MS-3. `deleted` is a tombstone and is never served. */
export const ASSET_STATES = ['uploading', 'processing', 'ready', 'failed'] as const
/** Closed and free of user text, so a reason is safe as a metric label. */
export const ASSET_FAILURES = [
  'unsupported_type', 'too_large', 'too_many_pixels', 'too_long', 'unreadable', 'timed_out', 'quota_exceeded',
] as const
/** What a kind accepts, judged by magic bytes on upload (SEC-25); processed audio is always `audio/mpeg`. */
export const MEDIA_TYPES: Record<AssetKind, readonly string[]> = {
  image: ['image/png', 'image/jpeg', 'image/webp'],
  audio: ['audio/mpeg', 'audio/mp4', 'audio/ogg', 'audio/wav'],
}
const ASSET_MAX_BYTES: Record<AssetKind, number> = { image: IMAGE_MAX_BYTES, audio: AUDIO_MAX_BYTES }
/** AUDIO-1: one ambience slot, one one-shot slot; a cue's kind is immutable (AUDIO-4). */
export const CUE_KINDS = ['ambience', 'one_shot'] as const
export type CueKind = (typeof CUE_KINDS)[number]
export const AUDIO_SLOTS = ['ambience', 'one_shot'] as const
const CUE_MAX_MS: Record<CueKind, number> = { ambience: AMBIENCE_MAX_MS, one_shot: ONE_SHOT_MAX_MS }
export const TABLE_ROLES = ['participant', 'guest'] as const
export const SESSION_STATES = ['live', 'ended'] as const
export const SESSION_ACTIONS = ['start', 'end', 'rotate'] as const
/** AUDIO-21, AUDIO-22: listening means playing and unmuted. */
export const PRESENCE_AUDIO = ['listening', 'muted', 'pending', 'idle', 'absent'] as const
export const GM_EVENT_KINDS = ['tool_lane', 'edit_lane', 'session', 'audio', 'slot', 'snapshot', 'presence', 'asset', 'ready', 'reconnect'] as const
export const TABLE_EVENT_KINDS = ['session', 'inactive', 'audio', 'slot', 'snapshot', 'ready', 'reconnect'] as const

const MediaTypeSchema = z.string().regex(/^(image|audio)\/[a-z0-9.+-]{1,32}$/)
const AltTextSchema = plainOneLine(1, ALT_MAX_CHARS)
const PixelsSchema = z.number().int().min(1).max(IMAGE_MAX_SIDE)
const DurationMsSchema = z.number().int().min(1).max(AMBIENCE_MAX_MS)
const CueTitleSchema = plainOneLine(1, CUE_TITLE_MAX_CHARS)
const mediaTypeFits = (kind: AssetKind, mediaType: string) => MEDIA_TYPES[kind].includes(mediaType)
/** An image needs alt text; an audio asset carries no text at all — its title is the cue's (AUDIO-29). */
const altFits = (kind: AssetKind, alt: string | null | undefined) => (kind === 'image') === (alt != null)
const MEDIA_TYPE_ISSUE = { path: ['media_type'], message: 'not a type this kind accepts' }
const ALT_ISSUE = { path: ['alt'], message: 'an image has alt text and an audio asset has none' }

/** Step one of an upload: what is coming, so the quota and the caps are checked before a byte (ADR MS-4). */
export const AssetCreateRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      command_id: CommandIdSchema,
      campaign_id: OpaqueIdSchema,
      kind: z.enum(ASSET_KINDS),
      media_type: MediaTypeSchema,
      size_bytes: z.number().int().min(1).max(AUDIO_MAX_BYTES),
      alt: AltTextSchema.nullish(),
    })
    .refine((request) => mediaTypeFits(request.kind, request.media_type), MEDIA_TYPE_ISSUE)
    .refine((request) => altFits(request.kind, request.alt), ALT_ISSUE)
    .refine((request) => request.size_bytes <= ASSET_MAX_BYTES[request.kind], {
      path: ['size_bytes'],
      message: 'over the cap for its kind',
    }),
)
export type AssetCreateRequest = z.infer<typeof AssetCreateRequestSchema>

/** The GM-side asset resource. Dimensions and duration exist only once the bytes
 * are processed; a failure carries a closed reason and never a message. */
export const AssetSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    asset_id: OpaqueIdSchema,
    campaign_id: OpaqueIdSchema,
    kind: z.enum(ASSET_KINDS),
    state: z.enum(ASSET_STATES),
    media_type: MediaTypeSchema,
    size_bytes: z.number().int().min(1).max(AUDIO_MAX_BYTES),
    width: PixelsSchema.nullable(),
    height: PixelsSchema.nullable(),
    duration_ms: DurationMsSchema.nullable(),
    alt: AltTextSchema.nullable(),
    failure: z.enum(ASSET_FAILURES).nullable(),
    created_at: TimestampSchema,
    updated_at: TimestampSchema,
  })
  .refine((asset) => mediaTypeFits(asset.kind, asset.media_type), MEDIA_TYPE_ISSUE)
  .refine((asset) => altFits(asset.kind, asset.alt), ALT_ISSUE)
  .refine((asset) => (asset.failure !== null) === (asset.state === 'failed'), {
    path: ['failure'],
    message: 'only a failed asset carries a failure, and every failed asset does',
  })
  .refine(
    (asset) => {
      const ready = asset.state === 'ready'
      const measured = asset.width !== null && asset.height !== null
      return (asset.kind === 'image' && ready) === measured && (asset.kind === 'audio' && ready) === (asset.duration_ms !== null)
    },
    { path: ['state'], message: 'a ready image has its dimensions, a ready audio asset its duration, and nothing else has them' },
  )
  .refine((asset) => asset.width === null || asset.height === null || asset.width * asset.height <= IMAGE_MAX_PIXELS, {
    path: ['width'],
    message: `an image is at most ${IMAGE_MAX_PIXELS} pixels`,
  })
  .refine((asset) => !(asset.state === 'ready' && asset.kind === 'audio') || asset.media_type === 'audio/mpeg', {
    path: ['media_type'],
    message: 'processed audio is audio/mpeg',
  })
export type Asset = z.infer<typeof AssetSchema>

/** What a table client is given instead of an asset id (SEC-15): a per-slot handle
 * that dies with its slot, the type, and what a player needs to lay it out. */
export const TableAssetRefSchema = z
  .object({
    handle: OpaqueIdSchema,
    kind: z.enum(ASSET_KINDS),
    media_type: MediaTypeSchema,
    width: PixelsSchema.nullable(),
    height: PixelsSchema.nullable(),
    duration_ms: DurationMsSchema.nullable(),
  })
  .refine((ref) => mediaTypeFits(ref.kind, ref.media_type), MEDIA_TYPE_ISSUE)
  .refine(
    (ref) => {
      const image = ref.kind === 'image'
      return image === (ref.width !== null && ref.height !== null) && image !== (ref.duration_ms !== null)
    },
    { path: ['kind'], message: 'an image handle carries its dimensions and an audio handle its duration' },
  )
export type TableAssetRef = z.infer<typeof TableAssetRefSchema>

/** A cue record (LIB-26): a title and an immutable kind over a ready audio asset. */
export const CueSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    cue_id: OpaqueIdSchema,
    campaign_id: OpaqueIdSchema,
    title: CueTitleSchema,
    kind: z.enum(CUE_KINDS),
    asset_id: OpaqueIdSchema,
    duration_ms: DurationMsSchema,
    archived: z.boolean(),
    created_at: TimestampSchema,
    updated_at: TimestampSchema,
  })
  .refine((cue) => cue.duration_ms <= CUE_MAX_MS[cue.kind], { path: ['duration_ms'], message: 'too long for its kind' })
export type Cue = z.infer<typeof CueSchema>

export const CueCreateRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    command_id: CommandIdSchema,
    campaign_id: OpaqueIdSchema,
    asset_id: OpaqueIdSchema,
    title: CueTitleSchema,
    kind: z.enum(CUE_KINDS),
  }),
)
export type CueCreateRequest = z.infer<typeof CueCreateRequestSchema>

/** The title can be edited; the kind cannot (AUDIO-4), so it is not here. */
export const CueRenameRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), title: CueTitleSchema }),
)
export type CueRenameRequest = z.infer<typeof CueRenameRequestSchema>

/** Empty for no search; otherwise 2 to 100 characters after trimming (LIB-20). */
const searchTextSchema = z
  .string()
  .refine(isWellFormedText, WELL_FORMED)
  .refine(
    (value) => {
      const length = codePointLength(trimWire(value))
      return length === 0 || (length >= SEARCH_MIN_CHARS && length <= SEARCH_MAX_CHARS)
    },
    { message: `a search is ${SEARCH_MIN_CHARS} to ${SEARCH_MAX_CHARS} characters` },
  )
  .superRefine(refuseTrimmedPlainText)

/** The Cues category of the library (LIB-5, LIB-26), a request body like LibraryQuery. */
export const CueListQuerySchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    campaign_id: OpaqueIdSchema,
    search: searchTextSchema,
    sort: z.enum(LIBRARY_SORTS),
    archived: z.boolean(),
    cursor: CursorSchema.nullish(),
    limit: z.number().int().min(1).max(CUE_PAGE_MAX_ITEMS).nullish(),
  }),
)
export type CueListQuery = z.infer<typeof CueListQuerySchema>

export const CuePageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  campaign_id: OpaqueIdSchema,
  items: z.array(CueSchema).max(CUE_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type CuePage = z.infer<typeof CuePageSchema>

/** AUDIO-8: a push always starts at zero; the field stays for forward compatibility. */
const StartOffsetSchema = z.literal(0)
/** The audio epoch (AUDIO-28): every Stop and every committed push advances it. */
const AudioEpochSchema = z.number().int().min(0).max(WRITE_REVISION_MAX)
/** REVEAL-22, ED-9: the reveal epoch — every narrowing advances it, on an empty
 * slot too. AudioEpoch's twin, and a session row carries both. */
const RevealEpochSchema = z.number().int().min(0).max(WRITE_REVISION_MAX)
/** A slot's sequence (AUDIO-15): per slot, monotonic, assigned by the database. */
const SlotSequenceSchema = z.number().int().min(0).max(WRITE_REVISION_MAX)
/** A link generation (SEC-9): every frame names the one it was produced under. */
const LinkGenerationSchema = z.number().int().min(1).max(WRITE_REVISION_MAX)

/** Play to table (AUDIO-8); idempotent by command id, refused with a stale epoch (AUDIO-28). */
export const CuePlayRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    command_id: CommandIdSchema,
    cue_id: OpaqueIdSchema,
    audio_epoch: AudioEpochSchema,
    loop: z.boolean(),
    start_offset_ms: StartOffsetSchema.optional(),
  }),
)
export type CuePlayRequest = z.infer<typeof CuePlayRequestSchema>

/** AUDIO-9: a card's Stop names its cue; Stop all is `cue_id: null`. No epoch, never queued (X-3). */
export const CueStopRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    command_id: CommandIdSchema,
    cue_id: OpaqueIdSchema.nullable(),
  }),
)
export type CueStopRequest = z.infer<typeof CueStopRequestSchema>

const presenceHandle = z.string().length(32).regex(/^[A-Za-z0-9_-]{32}$/)
const settingsFields = { schema_version: z.literal(CONTRACT_VERSION), command_id: CommandIdSchema }
export const AudioSettingsRequestSchema = refusingProtoKeys(z.discriminatedUnion('enabled', [
  z.strictObject({ ...settingsFields, enabled: z.literal(true), audio_epoch: AudioEpochSchema }),
  z.strictObject({ ...settingsFields, enabled: z.literal(false) }),
]))
export type AudioSettingsRequest = z.infer<typeof AudioSettingsRequestSchema>
export const AudioSettingsAnswerSchema = refusingProtoKeys(z.strictObject({
  schema_version: z.literal(CONTRACT_VERSION), enabled: z.boolean(), audio_epoch: AudioEpochSchema,
}))
export type AudioSettingsAnswer = z.infer<typeof AudioSettingsAnswerSchema>
const presenceRegistrationFields = { schema_version: z.literal(CONTRACT_VERSION), registration: presenceHandle }
export const TablePresenceRegistrationSchema = refusingProtoKeys(z.strictObject(presenceRegistrationFields))
export type TablePresenceRegistration = z.infer<typeof TablePresenceRegistrationSchema>
export const TablePresenceRequestSchema = refusingProtoKeys(z.discriminatedUnion('action', [
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION), action: z.literal('open'),
    page_id: z.string().length(36).regex(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/),
    context: z.string().length(64).regex(/^[0-9a-f]{64}$/),
  }),
  z.strictObject({
    ...presenceRegistrationFields, action: z.literal('report'),
    revision: WriteRevisionSchema,
    state: z.enum(['pending', 'idle', 'listening', 'muted']),
    playing_handles: z.array(presenceHandle).max(TABLE_PLAYING_HANDLES_MAX),
  }),
  z.strictObject({ ...presenceRegistrationFields, action: z.literal('close') }),
]).refine(body => body.action !== 'report' || (
  (body.state === 'listening') === (body.playing_handles.length > 0)
  && new Set(body.playing_handles).size === body.playing_handles.length
)))
export type TablePresenceRequest = z.infer<typeof TablePresenceRequestSchema>

// ── Table sessions ───────────────────────────────────────────────────────────
// Reopened by threat model section 15.11 and rebuilt by 1kg.2.3 (L-14): no table
// link, no join, no enrolment, so no token is on the wire for any account. The
// one bearer secret left, the screen grant (SEC-48, D-13), leaves the server in
// a `Set-Cookie` header and is in no body.

/** One live screen of a live session, as its GM sees it: never the grant (SEC-5, SEC-48). */
const TableScreenSchema = z.object({
  screen_id: OpaqueIdSchema,
  created_at: TimestampSchema,
  last_seen_at: TimestampSchema.nullable(),
})
export type TableScreen = z.infer<typeof TableScreenSchema>

/** The GM's view of a session (REVEAL-2, REVEAL-17): its admission generation and its live screens. No secret. */
export const TableSessionSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    session_id: OpaqueIdSchema,
    campaign_id: OpaqueIdSchema,
    state: z.enum(SESSION_STATES),
    gen: LinkGenerationSchema,
    /** AUDIO-24: two GM tabs converge on the epoch the resource carries. */
    audio_epoch: AudioEpochSchema,
    /** REVEAL-22, ED-9: its twin, for the same reason. REVEAL-22 advances the
     * reveal epoch on EVERY narrowing, "on an empty slot too" — a Stop with
     * nothing live, a Rotate with nothing live, a participant removed. No slot
     * changed, so there is no `slot` frame to carry the new number, and a GM tab
     * whose own narrowing advanced it would otherwise send a stale epoch on its
     * next Confirm and get a 409 for an ordinary stop-then-reveal. */
    reveal_epoch: RevealEpochSchema,
    started_at: TimestampSchema,
    ends_at: TimestampSchema,
    ended_at: TimestampSchema.nullable(),
    audio: z.boolean(),
    /** The live grants of a live session, oldest first; none once it has ended. */
    screens: z.array(TableScreenSchema).max(TABLE_SCREENS_MAX),
  })
  .refine((session) => (session.ended_at !== null) === (session.state === 'ended'), {
    path: ['ended_at'],
    message: 'an ended session says when, and a live one does not',
  })
  .refine((session) => Date.parse(session.ends_at) > Date.parse(session.started_at), {
    path: ['ends_at'],
    message: 'a session ends after it starts',
  })
  .refine((session) => session.screens.length === 0 || session.state === 'live', {
    path: ['screens'],
    message: 'an ended session has no live screen',
  })
export type TableSession = z.infer<typeof TableSessionSchema>

/** Start, End and Rotate (REVEAL-17), idempotent by command id. The path names the
 * campaign; End and Rotate name their session, and Start names none. */
export const TableSessionRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      command_id: CommandIdSchema,
      action: z.enum(SESSION_ACTIONS),
      session_id: OpaqueIdSchema.optional(),
    })
    .refine((request) => (request.session_id !== undefined) === (request.action !== 'start'), {
      path: ['session_id'],
      message: 'End and Rotate name their session, and Start names none',
    }),
)
export type TableSessionRequest = z.infer<typeof TableSessionRequestSchema>

/** The answer to a session request and to the status read; `null` for a campaign that never started one. No token. */
export const TableSessionAnswerSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  session: TableSessionSchema.nullable(),
})
export type TableSessionAnswer = z.infer<typeof TableSessionAnswerSchema>

/** POST /table/screen: the owner makes this browser a table screen (SEC-48, D-13). */
export const ScreenMintRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), campaign_id: OpaqueIdSchema }),
)
export type ScreenMintRequest = z.infer<typeof ScreenMintRequestSchema>

/** When the new screen's grant ends. No id, no generation (SEC-15); the grant is in the `Set-Cookie` alone. */
export const ScreenMintAnswerSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  ends_at: TimestampSchema,
})
export type ScreenMintAnswer = z.infer<typeof ScreenMintAnswerSchema>

/** POST /table/leave (SEC-49): names nothing; the grant it ends is the request's cookie. */
export const TableLeaveRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION) }),
)
export type TableLeaveRequest = z.infer<typeof TableLeaveRequestSchema>

/** GET /table/identity identifies the exit available to this browser. */
export const TableIdentitySchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  kind: z.enum(['account', 'screen']),
})
export type TableIdentity = z.infer<typeof TableIdentitySchema>

/** GET /table/snapshot?campaign_id= (1kg.7.2): the campaign is in the query (SEC-43); the principal is the cookie. */
export const TableSnapshotQuerySchema = refusingProtoKeys(z.strictObject({ campaign_id: OpaqueIdSchema }))
export type TableSnapshotQuery = z.infer<typeof TableSnapshotQuerySchema>

/** What the deployment has switched on (RAIL-10, AE-58): the answer to the lookup
 * a GM client makes once per load. A newer server may add a switch; it is
 * stripped, because this client's registry cannot name a tool for it. */
export const CapabilitiesSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  image_generation: z.boolean(),
  audio_cues: z.boolean(),
})
export type Capabilities = z.infer<typeof CapabilitiesSchema>

// ── Reveal ───────────────────────────────────────────────────────────────────
// The family through which GM-private text could reach a player, so its shapes
// are a security boundary (1kg.1.6). A table client is told less than the GM at
// every turn: no epoch, no link generation, no session id, no participant id
// (SEC-15, REVEAL-24, threat model 8.2 and 8.3).

/** A mask never lists more keys than a document has fields to change. */
export const MASK_MAX_KEYS = MAX_CHANGED_FIELDS
/** One table slot, plus one per participant (AUD-8). */
export const REVEAL_MAX_SLOTS = PRESENCE_MAX_PARTICIPANTS + 1

/**
 * REVEAL-9, ED-8: `all` is never stored and never sent — the client expands it
 * into the keys that exist at the moment the GM decides, so a field added later
 * is never revealed by a wildcard. It is a *word*, not a pattern: `all` matches
 * the field-key shape, while `*` and `%` do not, so it is refused by name.
 */
export const RESERVED_MASK_KEYS: readonly string[] = ['all']

/** A field key as a mask, a GM-side slot and a projection name it. */
export const MaskKeySchema = FieldKeySchema.refine((key) => !RESERVED_MASK_KEYS.includes(key), {
  message: 'a mask lists field keys, never a wildcard',
})

/**
 * REVEAL-10, ED-5: the **allowlist** of the fields every type shares — one
 * answer, in one place, to *may this field reach a player*. It is `1kg.5.3`'s
 * per-field `revealable` rule (`registry.json` → `common_field_rules`), held
 * here as a constant because `registry.ts` imports this module and so cannot be
 * imported back; both suites pin it to that file, for every type, so the two
 * cannot drift. `tags` is off it, on every type.
 */
export const REVEALABLE_COMMON_FIELDS: readonly string[] = ['name', 'qualifier']

/** The same allowlist for each type's **own** fields (`registry.json` →
 * `document_types[].field_rules`). It is an allowlist and not an opt-out list: a
 * key whose rule does not say `revealable` is not revealable, so a field a type
 * gains later is withheld until the registry says otherwise — `npc.true_identity`
 * is ED-20's worked case and is absent below. */
export const REVEALABLE_FIELDS: Readonly<Record<DocumentTypeId, readonly string[]>> = {
  npc: ['portrait', 'voice', 'tell', 'attitude', 'wants', 'leverage', 'if_attacked', 'notes'],
  statblock: ['ac', 'ac_note', 'hp', 'hit_dice', 'speed', 'size', 'creature_type', 'alignment', 'abilities', 'saving_throws', 'skills', 'damage_immunities', 'condition_immunities', 'senses', 'languages', 'challenge_rating', 'xp', 'traits', 'actions', 'bonus_actions', 'reactions', 'legendary_actions'],
  handout: ['portrait', 'body'],
  'session-notes': ['session', 'date', 'present', 'recap', 'beats', 'loose_threads'],
  'quest-log': ['open_threads', 'cold_threads', 'resolved_threads'],
  'character-sheet': ['portrait', 'ac', 'hp', 'speed', 'abilities', 'features', 'equipment', 'notes'],
  lore: ['region', 'era', 'status', 'summary', 'history', 'rumours'],
  encounter: ['difficulty', 'xp_budget', 'party_level', 'setup', 'combatants', 'terrain', 'outcome'],
}

/** The keys of `type` a mask may name, and the kind each holds (REVEAL-10, ED-5).
 * The allowlist is intersected with what the type declares, so a key on the list
 * that the type does not declare has no kind and cannot be projected — unknown is
 * never revealable (X-8). */
export function revealableFields(type: DocumentTypeId): Record<string, FieldKind> {
  const allowed = new Set([...REVEALABLE_COMMON_FIELDS, ...REVEALABLE_FIELDS[type]])
  const declared = { ...COMMON_FIELDS, ...DOC_TYPE_FIELDS[type] }
  return Object.fromEntries(Object.entries(declared).filter(([key]) => allowed.has(key)))
}

/**
 * Who a reveal is for (AUD-2, ED-10, owner decision O-3): the whole table, or
 * **one or more participants by id**. A reveal to one player is a list of one;
 * there is no separate singular shape, because a group display is per-recipient
 * copies of one disclosure.
 *
 * A named group is expanded by the client into its member ids at the moment the
 * GM confirms, exactly as `all` is expanded into field keys (ED-8) — so no group
 * id and no wildcard ever travels or is stored, and a group whose membership
 * changes later cannot silently widen a live reveal. An audience is an identity,
 * never a credential and never an alias (AUD-11), so an alias is refused even
 * beside an id. Nothing ties an audience to a document type: owner decision O-2
 * makes a participant audience legal for any type.
 *
 * Since O-3 gave a **slot** its own shape (`RevealSlotRef`), an audience travels
 * in one place only — `RevealRequest.audience` — so it is a request shape, and
 * refuses a `__proto__` key like every other thing a client sends.
 *
 * The addendum says only "bounded". `PRESENCE_MAX_PARTICIPANTS` is the
 * **roster** bound — revealing to everyone on it is the largest list that can
 * exist — and is deliberately looser than SEC-10's 24 credentials and RT-8's 12
 * connections, which count who holds the link and who is connected, not who may
 * be named. A Confirm may name a participant who has not enrolled at all
 * (AUD-10).
 */
export const RevealAudienceSchema = refusingProtoKeys(
  z.discriminatedUnion('kind', [
    z.strictObject({ kind: z.literal('table') }),
    z.strictObject({
      kind: z.literal('participants'),
      participant_ids: z
        .array(OpaqueIdSchema)
        .min(1)
        .max(PRESENCE_MAX_PARTICIPANTS)
        .refine((ids) => new Set(ids).size === ids.length, { message: 'a recipient list names each participant once' }),
    }),
    // TA-5, threat model 15.11: the server expands it to the accepted, GM-confirmed seats; no list travels.
    z.strictObject({ kind: z.literal('everyone_seated') }),
  ]),
)
export type RevealAudience = z.infer<typeof RevealAudienceSchema>

/** A **slot** is one region, so it names one participant, while an audience may
 * name many: one Confirm to three players fills three slots with three copies of
 * one disclosure (O-3). */
export const RevealSlotRefSchema = z.discriminatedUnion('kind', [
  z.strictObject({ kind: z.literal('table') }),
  z.strictObject({ kind: z.literal('participant'), participant_id: OpaqueIdSchema }),
])
export type RevealSlotRef = z.infer<typeof RevealSlotRefSchema>

/** The keys one Confirm shows, explicit and non-empty (REVEAL-9, ED-8). A mask is
 * a set: a repeat would make the ledger's one row per field ambiguous (ED-17). */
const MaskSchema = z
  .array(MaskKeySchema)
  .min(1)
  .max(MASK_MAX_KEYS)
  .refine((keys) => new Set(keys).size === keys.length, { message: 'a mask names each field once' })

/**
 * Confirm (REVEAL-5, ED-9): one atomic mutation covering reveal, update, replace
 * and move — the server derives which, and the request never says. It names the
 * **sealed** version the sheet displayed (CANVAS-34), the mask as explicit keys,
 * the audience, and **both** the session it was composed for and that session's
 * reveal epoch, so a number from last night can never match tonight. No campaign
 * id: the session names the campaign, and ownership is the route's (SEC-3).
 */
export const RevealRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    command_id: CommandIdSchema,
    document_id: OpaqueIdSchema,
    session_id: OpaqueIdSchema,
    reveal_epoch: RevealEpochSchema,
    version: VersionNumberSchema,
    mask: MaskSchema,
    audience: RevealAudienceSchema,
  }),
)
export type RevealRequest = z.infer<typeof RevealRequestSchema>

export const PlayerDocumentCopyRequestSchema = refusingProtoKeys(z.strictObject({
  schema_version: z.literal(CONTRACT_VERSION),
  source: z.discriminatedUnion('kind', [
    z.strictObject({ kind: z.literal('table'), disclosure_id: OpaqueIdSchema.nullish() }),
    z.strictObject({ kind: z.literal('current'), mask: MaskSchema, expected_version: VersionNumberSchema.nullish() }),
  ]),
}))
export type PlayerDocumentCopyRequest = z.infer<typeof PlayerDocumentCopyRequestSchema>

export const PlayerDocumentCopySchema = z.strictObject({
  schema_version: z.literal(CONTRACT_VERSION),
  source: z.enum(['table', 'current']),
  type: z.enum(DOCUMENT_TYPE_IDS),
  version_number: VersionNumberSchema,
  filename: z.string().regex(/^[a-z0-9-]{1,98}\.md$/),
  markdown: z.string().min(1).refine(isWellFormedText, WELL_FORMED),
})
export type PlayerDocumentCopy = z.infer<typeof PlayerDocumentCopySchema>

/**
 * Stop showing (REVEAL-6, REVEAL-22). A Stop names a **document**, or **all**.
 *
 * REVEAL-22 is *a Stop clears a slot only if it holds what the Stop names*. A
 * slot-scoped Stop could not honour that — it named an audience and nothing
 * else — so tab A's retried slot Stop (REVEAL-16 retries with backoff) would
 * clear whatever tab B had deliberately revealed into that slot meanwhile.
 * Naming the document makes the rule hold by construction: a GM client always
 * knows the document, because every slot's document id is in the reveal
 * picture, and a document has at most one live disclosure (owner decision O-3,
 * amending ED-15's "at most one slot"), so what the Stop names is unambiguous
 * however many copies that disclosure has — a Stop on the document clears every
 * copy.
 *
 * **No epoch on any Stop** (X-3): a narrowing is never stale, never queued and
 * never refused for state, so there is no number to be stale against —
 * `strictObject` is what makes sending one an error. There is no Retract in v1
 * (ED-16).
 */
export const RevealStopRequestSchema = refusingProtoKeys(
  z.discriminatedUnion('scope', [
    z.strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      command_id: CommandIdSchema,
      scope: z.literal('document'),
      document_id: OpaqueIdSchema,
    }),
    z.strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      command_id: CommandIdSchema,
      scope: z.literal('all'),
    }),
  ]),
)
export type RevealStopRequest = z.infer<typeof RevealStopRequestSchema>

/** ADR 7.4: `document` is the **only** member in v1. Adding one later *is* a
 * version bump; reserving the discriminator buys a v1 table client a neutral
 * placeholder for an unknown kind rather than a parse failure. */
export const CONTENT_KINDS = ['document'] as const
export type ContentKind = (typeof CONTENT_KINDS)[number]

/** REVEAL-5, ED-9: "present and non-empty" has to mean a player sees something.
 * A value that trimming empties renders as a blank heading on a table, so a
 * projection refuses it where a document would keep it. The trim is the
 * contract's own (`trimWire`), so both sides agree on what "blank" is. */
const notBlank = <T extends ZodType<string>>(schema: T) =>
  schema.refine((value) => trimWire(value) !== '', { message: 'a revealed value is blank if trimming empties it' })

/** ED-9: a block a player is shown carries scores, not gaps. A document spells a
 * score that is not known by leaving its key out (requirement 7e), and so does a
 * projection of it, so no cell is drawn empty under a masked heading. */
const presentAbilitiesShape = Object.fromEntries(
  ABILITY_KEYS.map((key) => [key, z.number().int().min(ABILITY_SCORE_MIN).max(ABILITY_SCORE_MAX).optional()]),
)
const PresentAbilitiesSchema = z
  .object(presentAbilitiesShape)
  .refine((block) => ABILITY_KEYS.some((key) => block[key] !== undefined), { message: 'a block a table is shown holds at least one score' })

/** One named block as a player sees it: a heading **and** its body, both present.
 * A document may hold a trait whose text is still empty; projecting it would put a
 * lone heading on a table, which REVEAL-5's *present and non-empty* rules out. */
const PresentEntrySchema = z.object({
  name: notBlank(plainOneLine(1, TEXT_FIELD_MAX_CHARS)),
  text: notBlank(plainText(1, LIST_ITEM_MAX_CHARS)),
})

/** The same kinds a document declares, but a masked key is **present and
 * non-empty** in the pinned version (REVEAL-5, ED-9), so nothing clears to a
 * blank heading on a table; and an asset is the per-slot handle, never the
 * GM-side AssetRef (SEC-15). Every kind `1kg.5.3` declares has a shape here: an
 * `integer` is a count a player may read, never an id and never a revision, and it
 * is present rather than null. The switch is exhaustive on purpose — a kind added
 * without a table shape must stop this file compiling, not reach a table. */
function projectionValueSchema(kind: FieldKind): ZodType<unknown> {
  switch (kind) {
    case 'text':
      return notBlank(plainOneLine(1, TEXT_FIELD_MAX_CHARS))
    case 'prose':
      return notBlank(plainText(1, PROSE_FIELD_MAX_CHARS))
    case 'text_list':
      return z.array(notBlank(plainText(1, LIST_ITEM_MAX_CHARS))).min(1).max(LIST_FIELD_MAX_ITEMS)
    case 'asset':
      return TableAssetRefSchema
    case 'integer':
      return z.number().int().min(INTEGER_FIELD_MIN).max(INTEGER_FIELD_MAX)
    case 'abilities':
      return PresentAbilitiesSchema
    case 'entry_list':
      return z.array(PresentEntrySchema).min(1).max(LIST_FIELD_MAX_ITEMS)
  }
}

/**
 * Whether a field's value is something a player could be shown: the client twin
 * of the server's `reveals._present` (1kg.7.3). A reveal sheet offers a row only
 * when this holds, so it never ticks a field the server would refuse as empty.
 * An `asset` is present as the GM-side reference; the table's per-slot handle is
 * minted by the server, so there is nothing to check beyond its being set. Every
 * other kind is judged by the projection's own shape, so the two cannot disagree
 * about what "present and non-empty" means (REVEAL-5, ED-9).
 */
export function presentForReveal(kind: FieldKind, value: unknown): boolean {
  if (kind === 'asset') return value !== null && value !== undefined
  return projectionValueSchema(kind).safeParse(value).success
}

/** One masked field as a player sees it: the key, and the text. The heading is
 * NOT on the wire — a table client renders the registry's label for
 * `(type, key)`, which its bundle already holds (`labelFor` in `registry.ts`) —
 * so the projection has no free-text member at all and a title, an alias, a
 * filename, a version or an id has nowhere to ride (TABLE-3, SEC-15). The page
 * title is still built from the projection: the name appears only when `name` is
 * masked. */
const ProjectedFieldSchema = z.object({
  key: MaskKeySchema,
  /** The shapes a field kind can take on a table, mirroring the server's union.
   * It is NOT `z.unknown()`: the refinement below only *tests* the value against
   * the type's declared kind, so an unknown would survive verbatim and carry
   * whatever rode inside it — an `asset_id`, a filename, a GM note — straight
   * through a client that is supposed to strip them (SEC-15, REVEAL-21).
   * Declaring the union is what makes the strip happen, and that is why the two
   * structured kinds are spelled out here as well as in the per-kind check. */
  value: z.union([
    z.string(),
    z.array(z.string()),
    TableAssetRefSchema,
    z.number(),
    PresentAbilitiesSchema,
    z.array(z.object({ name: z.string(), text: z.string() })),
  ]),
})

/**
 * What a table client is given, and the whole of it (SEC-14, SEC-15). It is
 * **built** from a sealed version, a mask and an audience by one server-side
 * builder, never derived by deleting keys from a GM payload, and the same
 * builder answers the player-safe export and print (EXPORT-3, EXPORT-7). This
 * schema is the second half of that guarantee: an asset id, a version number,
 * either epoch, another slot's sequence, a title outside the mask, an alias or
 * any eligibility class is a validation failure rather than a leak.
 */
export const TableProjectionSchema = z
  .object({
    content_kind: z.literal('document'),
    type: z.enum(DOCUMENT_TYPE_IDS),
    fields: z.array(ProjectedFieldSchema).min(1).max(MASK_MAX_KEYS),
  })
  .superRefine((projection, ctx) => {
    const revealable = revealableFields(projection.type)
    const seen = new Set<string>()
    projection.fields.forEach((field, index) => {
      if (seen.has(field.key)) {
        ctx.addIssue({ code: 'custom', path: ['fields', index, 'key'], message: 'a projection shows each field once' })
        return
      }
      seen.add(field.key)
      if (!Object.hasOwn(revealable, field.key)) {
        ctx.addIssue({ code: 'custom', path: ['fields', index, 'key'], message: 'that field is not revealable for this type' })
        return
      }
      const kind = revealable[field.key]
      if (!projectionValueSchema(kind).safeParse(field.value).success) {
        ctx.addIssue({ code: 'custom', path: ['fields', index, 'value'], message: `not a present ${kind} value` })
      }
    })
  })
export type TableProjection = z.infer<typeof TableProjectionSchema>

/**
 * What one slot holds, as the **GM** sees it — the GM channel and `GmSnapshot`
 * only (threat model 8.3: reveal state, with the epoch, every slot, version
 * numbers and mask keys, is GM yes / participant never / guest never).
 *
 * `stale_text` is the alignment's "whether a newer version exists", named for
 * the predicate REVEAL-8 fixes: the comparison is of **text**, not of version
 * numbers, so ten autosaves raise one notice and reverting the text clears it.
 * `pending_delivery` is AUD-10 — a reveal to a participant who is **not
 * enrolled, or enrolled and not currently connected** confirms normally and
 * waits, and never falls back to the table. Both cases are one flag because they
 * are one fact for the GM, "nobody is reading this yet"; it is **per entry**,
 * because one participant may be waiting while the others holding copies of the
 * same disclosure are not.
 *
 * `disclosure_id` is owner decision O-3: a group display is per-recipient copies
 * of ONE disclosure, and every copy carries its id. It is what makes "stop all
 * copies" expressible, and what tells the GM's indicator that three slots are
 * one act rather than three.
 */
export const RevealLiveSchema = z
  .object({
    disclosure_id: OpaqueIdSchema,
    document_id: OpaqueIdSchema,
    type: z.enum(DOCUMENT_TYPE_IDS),
    version: VersionNumberSchema,
    mask: MaskSchema,
    stale_text: z.boolean(),
    pending_delivery: z.boolean(),
  })
  .refine((live) => live.mask.every((key) => Object.hasOwn(revealableFields(live.type), key)), {
    path: ['mask'],
    message: "a slot's mask names only fields that are revealable for its type",
  })
export type RevealLive = z.infer<typeof RevealLiveSchema>

/** One slot of the live session, GM-side. `live` is null for a slot the GM can
 * see and which is empty; a slot a client is **not** entitled to is absent
 * rather than marked, because a marker would confirm it exists (WT-7). */
const RevealSlotSchema = z
  .object({ slot: RevealSlotRefSchema, seq: SlotSequenceSchema, live: RevealLiveSchema.nullable() })
  .refine((entry) => !(entry.live?.pending_delivery && entry.slot.kind === 'table'), {
    path: ['live', 'pending_delivery'],
    message: 'only a participant slot can be waiting for a device',
  })

/** A slot's identity as a string. Namespaced, because `table` is a legal
 * participant id and would otherwise collide with the table slot. */
export const revealSlotKey = (slot: RevealSlotRef): string => (slot.kind === 'participant' ? `p:${slot.participant_id}` : 'table')

/**
 * The GM's whole reveal picture, carried by the GM channel's `snapshot` frame and
 * nothing else: the session, its generation, its epoch, one entry per slot.
 *
 * The table slot is ALWAYS listed — "nothing revealed" is the table slot present
 * and empty, never an absent entry, because a GM client must not read missing
 * state as "nothing revealed" (REVEAL-13).
 *
 * Owner decision O-3, amending section 7.1, REVEAL-7 and NG-20: a DOCUMENT has
 * at most one live disclosure, and a disclosure is EITHER the table slot alone
 * OR one or more participant slots. Mixing them would make "stop all copies"
 * ambiguous and let a player's private copy be mistaken for the shared one.
 */
export const RevealStateSchema = z
  .object({
    session_id: OpaqueIdSchema,
    gen: LinkGenerationSchema,
    reveal_epoch: RevealEpochSchema,
    slots: z.array(RevealSlotSchema).min(1).max(REVEAL_MAX_SLOTS),
  })
  .refine((state) => new Set(state.slots.map((entry) => revealSlotKey(entry.slot))).size === state.slots.length, {
    path: ['slots'],
    message: 'a slot is listed once',
  })
  .refine((state) => state.slots.some((entry) => entry.slot.kind === 'table'), {
    path: ['slots'],
    message: 'the reveal picture always lists the table slot',
  })
  .refine(
    (state) => {
      const live = state.slots.flatMap((entry) => (entry.live ? [{ slot: entry.slot, held: entry.live }] : []))
      const byDocument = new Map<string, Set<string>>()
      const byDisclosure = new Map<string, Set<string>>()
      const onTheTable = new Set<string>()
      const privately = new Set<string>()
      for (const { slot, held } of live) {
        if (!byDocument.has(held.document_id)) byDocument.set(held.document_id, new Set())
        byDocument.get(held.document_id)?.add(held.disclosure_id)
        if (!byDisclosure.has(held.disclosure_id)) byDisclosure.set(held.disclosure_id, new Set())
        byDisclosure.get(held.disclosure_id)?.add(held.document_id)
        ;(slot.kind === 'table' ? onTheTable : privately).add(held.disclosure_id)
      }
      if ([...byDocument.values()].some((ids) => ids.size > 1)) return false
      if ([...byDisclosure.values()].some((documents) => documents.size > 1)) return false
      return ![...onTheTable].some((id) => privately.has(id))
    },
    { path: ['slots'], message: 'a document has at most one live disclosure, and a disclosure is the table or its participant copies' },
  )
export type RevealState = z.infer<typeof RevealStateSchema>

/** The GM's reveal picture as a top-level answer: the read, a Confirm and a Stop (1kg.7.2).
 * `state` is null only when the campaign has no live session. */
export const RevealAnswerSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  state: RevealStateSchema.nullable(),
})
export type RevealAnswer = z.infer<typeof RevealAnswerSchema>

// ── Realtime events ──────────────────────────────────────────────────────────
// Two channels, two unions (ADR RT-1, threat model 8.3). Every frame carries its
// own schema_version; the heartbeat is an SSE comment, not an event. `snapshot`
// and `slot` arrive with the reveal family.

const eventBase = { schema_version: z.literal(CONTRACT_VERSION) }

/** AUDIO-3: a one-shot never loops, and is at most 30 s. */
const playingFitsSlot = (slot: string, playing: { loop: boolean; duration_ms: number } | null) =>
  playing === null || slot !== 'one_shot' || (!playing.loop && playing.duration_ms <= ONE_SHOT_MAX_MS)
const SLOT_ISSUE = { path: ['playing'], message: 'a one-shot never loops and is at most 30 seconds' }

/** What a slot holds, as the GM sees it: the cue by id and title (AUDIO-11). */
const GmPlayingSchema = z.object({
  cue_id: OpaqueIdSchema,
  title: CueTitleSchema,
  started_at: TimestampSchema,
  start_offset_ms: StartOffsetSchema,
  loop: z.boolean(),
  duration_ms: DurationMsSchema,
})

const ToolLaneEventSchema = z.object({
  ...eventBase,
  event: z.literal('tool_lane'),
  conversation_id: OpaqueIdSchema,
  entry_id: OpaqueIdSchema,
  invocation: ToolInvocationSchema,
})
const EditLaneEventSchema = z.object({
  ...eventBase,
  event: z.literal('edit_lane'),
  conversation_id: OpaqueIdSchema,
  entry_id: OpaqueIdSchema,
  invocation: EditInvocationSchema,
})
const GmSessionEventSchema = z.object({ ...eventBase, event: z.literal('session'), session: TableSessionSchema })
const GmAudioEventSchema = z
  .object({
    ...eventBase,
    event: z.literal('audio'),
    session_id: OpaqueIdSchema,
    gen: LinkGenerationSchema,
    audio_epoch: AudioEpochSchema,
    slot: z.enum(AUDIO_SLOTS),
    seq: SlotSequenceSchema,
    playing: GmPlayingSchema.nullable(),
  })
  .refine((frame) => playingFitsSlot(frame.slot, frame.playing), SLOT_ISSUE)
/** AUD-11: an alias travels only on the GM's channel. */
const ParticipantPresenceSchema = z.object({
  participant_id: OpaqueIdSchema,
  alias: oneLine(1, GM_PRESENCE_ALIAS_MAX_CHARS),
  audio: z.enum(PRESENCE_AUDIO),
})
const count = z.number().int().min(0).max(GM_PRESENCE_COUNT_MAX)
/** Guests are counted, never named (AUDIO-21). */
const GuestPresenceSchema = z
  .object({ connected: count, listening: count, muted: count, pending: count })
  .refine((guests) => guests.listening + guests.muted + guests.pending <= guests.connected, {
    path: ['connected'],
    message: 'guest states cannot exceed the guests connected',
  })
const PresenceEventSchema = z.object({
  ...eventBase,
  event: z.literal('presence'),
  session_id: OpaqueIdSchema,
  gen: LinkGenerationSchema,
  participants: z.array(ParticipantPresenceSchema).max(PRESENCE_MAX_PARTICIPANTS),
  guests: GuestPresenceSchema,
})
/** One reveal slot changed (REVEAL-22, ADR RT-4) — the GM's twin of GmAudioEvent:
 * it names the session, the generation it was produced under (SEC-9) and the
 * reveal epoch, because the GM's next Confirm must carry that number. */
const GmSlotEventSchema = z
  .object({
    ...eventBase,
    event: z.literal('slot'),
    session_id: OpaqueIdSchema,
    gen: LinkGenerationSchema,
    reveal_epoch: RevealEpochSchema,
    slot: RevealSlotRefSchema,
    seq: SlotSequenceSchema,
    live: RevealLiveSchema.nullable(),
  })
  .refine((frame) => !(frame.live?.pending_delivery && frame.slot.kind === 'table'), {
    path: ['live', 'pending_delivery'],
    message: 'only a participant slot can be waiting for a device',
  })
/** The whole reveal picture in one frame (ADR RT-4), so a GM tab that has seen
 * `ready` knows every slot and the epoch — and never reads missing state as
 * "nothing revealed" (REVEAL-13). */
const GmRevealSnapshotEventSchema = z.object({ ...eventBase, event: z.literal('snapshot'), state: RevealStateSchema })
/** An asset changed state (ADR MS-3): the GM's `Still processing…` ends here. */
const GmAssetEventSchema = z.object({ ...eventBase, event: z.literal('asset'), asset: AssetSchema })
/** The snapshot is complete; what follows is live (ADR RT-4) — the boundary TABLE-7 needs. */
const GmReadyEventSchema = z.object({ ...eventBase, event: z.literal('ready') })
/** The server is closing this stream on purpose (ADR RT-3); reopen with backoff. */
const GmReconnectEventSchema = z.object({ ...eventBase, event: z.literal('reconnect') })

export const GmEventSchema = z.discriminatedUnion('event', [
  ToolLaneEventSchema,
  EditLaneEventSchema,
  GmSessionEventSchema,
  GmAudioEventSchema,
  GmSlotEventSchema,
  GmRevealSnapshotEventSchema,
  PresenceEventSchema,
  GmAssetEventSchema,
  GmReadyEventSchema,
  GmReconnectEventSchema,
])
export type GmEvent = z.infer<typeof GmEventSchema>

/** A snapshot ends with `ready` and holds no `reconnect`: `ready` is the boundary a
 * client trusts nothing before (TABLE-7); a reconnect belongs to a stream. */
const endsWithReady = (frames: ReadonlyArray<{ event: string }>) =>
  frames.length > 0 && frames[frames.length - 1].event === 'ready' && !frames.some((frame) => frame.event === 'reconnect')
const SNAPSHOT_ISSUE = { path: ['frames'], message: 'a snapshot ends with ready and never carries a reconnect' }

/** ADR RT-4: a snapshot is **complete** before `ready`, so a client that has seen
 * `ready` knows every slot it is entitled to — and never reads the absence of the
 * picture as "nothing revealed" (REVEAL-13). A live channel carries exactly one
 * `snapshot` frame; one with no live session carries none, which is why the
 * no-session and inactive-table snapshots stay valid as they are (TABLE-9). */
const oneRevealPictureWhileLive = (frames: ReadonlyArray<{ event: string }>, live: boolean) =>
  frames.filter((frame) => frame.event === 'snapshot').length === (live ? 1 : 0)
const PICTURE_ISSUE = {
  path: ['frames'],
  message: 'a live snapshot carries one reveal picture, and one with no session carries none',
}

/** The GM channel read as a resource — a stream's opening frames, and the polling mode of ADR RT-9. */
export const GmSnapshotSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    frames: z.array(GmEventSchema).min(1).max(GM_SNAPSHOT_MAX_FRAMES),
  })
  .refine((snapshot) => endsWithReady(snapshot.frames), SNAPSHOT_ISSUE)
  .refine((snapshot) => snapshot.frames.filter((frame) => frame.event === 'session').length <= 1, {
    path: ['frames'],
    message: 'a snapshot describes one session',
  })
  .refine(
    (snapshot) =>
      oneRevealPictureWhileLive(
        snapshot.frames,
        snapshot.frames.some((frame) => frame.event === 'session' && frame.session.state === 'live'),
      ),
    PICTURE_ISSUE,
  )
  // ED-9: the reveal epoch is PER SESSION, so a picture from another session —
  // or from a generation before a Rotate — is exactly the "number from last
  // night" a Confirm must never be able to match.
  .refine((snapshot) => {
    const session = snapshot.frames.find((frame) => frame.event === 'session')
    if (session === undefined || session.session.state !== 'live') return true
    return snapshot.frames
      .filter((frame) => frame.event === 'snapshot')
      .every((frame) => frame.state.session_id === session.session.session_id && frame.state.gen === session.session.gen)
  }, { path: ['frames'], message: 'a reveal picture describes the session and generation beside it' })
export type GmSnapshot = z.infer<typeof GmSnapshotSchema>

/** A live session as a table client may know it (AUDIO-19), and this device's own role. */
const TableSessionEventSchema = z.object({
  ...eventBase,
  event: z.literal('session'),
  audio: z.boolean(),
  role: z.enum(TABLE_ROLES),
})
/** Ended, expired or rotated: one generic event, then the connection closes (TABLE-9). */
const TableInactiveEventSchema = z.object({ ...eventBase, event: z.literal('inactive') })
/** What a slot holds, as a table client sees it: a handle, never a title (AUDIO-29). */
const TablePlayingSchema = z
  .object({
    asset: TableAssetRefSchema,
    started_at: TimestampSchema,
    start_offset_ms: StartOffsetSchema,
    loop: z.boolean(),
    duration_ms: DurationMsSchema,
  })
  .refine((playing) => playing.asset.kind === 'audio', { path: ['asset', 'kind'], message: 'a slot plays audio' })
const TableAudioEventSchema = z
  .object({
    ...eventBase,
    event: z.literal('audio'),
    slot: z.enum(AUDIO_SLOTS),
    seq: SlotSequenceSchema,
    playing: TablePlayingSchema.nullable(),
  })
  .refine((frame) => playingFitsSlot(frame.slot, frame.playing), SLOT_ISSUE)
/** How a **table** client is told which region a projection belongs in.
 * Deliberately *not* a RevealAudience: an audience carries a participant id, and
 * every table-side shape here is id-free (TableRole, ScreenMintAnswer). Which
 * participant `mine` is, the server resolves from the table principal, never
 * from a field (eligibility ADR section 4, SEC-15). */
export const TABLE_SLOT_NAMES = ['table', 'mine'] as const
export type TableSlotName = (typeof TABLE_SLOT_NAMES)[number]

const TableSlotSchema = z.object({
  slot: z.enum(TABLE_SLOT_NAMES),
  seq: SlotSequenceSchema,
  content: TableProjectionSchema.nullable(),
})
export type TableSlot = z.infer<typeof TableSlotSchema>

/** Threat model 8.2: a table client is entitled to the table slot and, with the
 * enrolled device credential, its own — and to nothing else. A slot it is NOT
 * entitled to is absent, never marked: a marker would confirm the slot exists
 * and that a private reveal is happening (WT-7, T-8). */
const entitledSlots = (slots: ReadonlyArray<{ slot: string }>) => {
  const names = slots.map((entry) => entry.slot)
  return names.includes('table') && new Set(names).size === names.length
}
const SLOTS_ISSUE = { path: ['slots'], message: 'a device sees the table slot and, at most, its own' }

/** One reveal slot changed, as a table client is told it — the twin of
 * TableAudioEvent: no session id, no generation, no epoch (SEC-15, REVEAL-24). */
const TableSlotEventSchema = z.object({
  ...eventBase,
  event: z.literal('slot'),
  slot: z.enum(TABLE_SLOT_NAMES),
  seq: SlotSequenceSchema,
  content: TableProjectionSchema.nullable(),
})
/** The whole picture this device is entitled to, in one frame (ADR RT-4). */
const TableRevealSnapshotEventSchema = z
  .object({
    ...eventBase,
    event: z.literal('snapshot'),
    slots: z.array(TableSlotSchema).min(1).max(TABLE_EVENT_MAX_SLOTS),
  })
  .refine((frame) => entitledSlots(frame.slots), SLOTS_ISSUE)
const TableReadyEventSchema = z.object({ ...eventBase, event: z.literal('ready') })
const TableReconnectEventSchema = z.object({ ...eventBase, event: z.literal('reconnect') })

export const TableEventSchema = z.discriminatedUnion('event', [
  TableSessionEventSchema,
  TableInactiveEventSchema,
  TableAudioEventSchema,
  TableSlotEventSchema,
  TableRevealSnapshotEventSchema,
  TableReadyEventSchema,
  TableReconnectEventSchema,
])
export type TableEvent = z.infer<typeof TableEventSchema>

/** Threat model 8.2, ED-10: a private slot exists for this device only with the
 * **enrolled device credential**, which is exactly what `role === 'participant'`
 * means on the wire. So a guest's resource holds no `mine` anywhere — not in the
 * picture and not as a later `slot` frame — and an enrolled device's picture is
 * exactly `table` and `mine`: for an entitled device, *absent* and *present and
 * empty* are different facts, and only the second is legal. */
function theRoleDecidesTheSlots(frames: readonly TableEvent[], role: string): boolean {
  const holdsMine = frames.some(
    (frame) =>
      (frame.event === 'slot' && frame.slot === 'mine') ||
      (frame.event === 'snapshot' && frame.slots.some((slot) => slot.slot === 'mine')),
  )
  if (role === 'guest') return !holdsMine
  return frames
    .filter((frame) => frame.event === 'snapshot')
    .every((picture) => picture.slots.some((slot) => slot.slot === 'mine'))
}
const ROLE_ISSUE = { path: ['frames'], message: "a guest sees the table slot alone; an enrolled device also sees its own" }

/** The one liveness predicate for a table resource — the twin of Python's
 * `_the_table_is_live`, and the only thing any rule below asks about liveness.
 *
 * Two facts, not one. `TableSessionEvent` exists only while live, so a `session`
 * frame is NECESSARY; but TABLE-9 makes `inactive` the frame a DEAD table sends,
 * so an `inactive` frame anywhere in the list is decisive against it. Holding a
 * session frame alone is not the test: a snapshot route answering a link the GM
 * has just rotated (SEC-9, TABLE-13) builds the `inactive` frame and then
 * appends the head frames it had buffered for the session it was serving —
 * session frame included — and a "no session frame" predicate would read that
 * resource as live and switch EVERY table rule off, letting the projection
 * travel in the reveal picture as readily as in a `slot` frame.
 *
 * Order carries no meaning here and neither does count: `inactive` says the
 * table is dead wherever it sits and however often it is repeated. The schema
 * additionally refuses the combination outright (`EXCLUSIVE_ISSUE`) — the two
 * frames are mutually exclusive in a well-formed resource — but that refusal is
 * the second line of defence, not the predicate. */
const tableIsLive = (frames: readonly TableEvent[]) =>
  frames.some((frame) => frame.event === 'session') && !frames.some((frame) => frame.event === 'inactive')
const EXCLUSIVE_ISSUE = { path: ['frames'], message: 'a resource is inactive or it has a session, never both' }

/** REVEAL-17 and AE-51: ending, expiring or rotating a link CLEARS EVERY
 * PROJECTION, so a resource that is not live (`tableIsLive`) shows nothing at
 * all. `oneRevealPictureWhileLive` says that of the picture; these two say it of
 * the incremental `slot` frames, the other half of the frames that can carry a
 * projection. Without them `[inactive, slot(mine, …), ready]` would be
 * emittable, handing private content to a device whose session is dead (SEC-9,
 * TABLE-13). A dead resource carries no role either, so `theRoleDecidesTheSlots`
 * never runs over it: `mine` is refused here rather than left unchecked.
 *
 * Two clauses with their own messages, matching the server's two refusals, so a
 * client diagnostic can tell an entitlement slip from a buffered projection.
 * An EMPTY `table` slot frame is the permitted half and stays legal:
 * `[inactive, slot(table, …, content: null), ready]` reports that a region holds
 * nothing, which is what a cleared table is. */
const aDeadResourceCarriesNoPrivateSlot = (frames: readonly TableEvent[], live: boolean) =>
  live || !frames.some((frame) => frame.event === 'slot' && frame.slot === 'mine')
const PRIVATE_SLOT_ISSUE = { path: ['frames'], message: 'a dead resource carries no private slot' }
const aDeadResourceShowsNothing = (frames: readonly TableEvent[], live: boolean) =>
  live || !frames.some((frame) => frame.event === 'slot' && frame.content !== null)
const DEAD_ISSUE = { path: ['frames'], message: 'a dead resource shows nothing' }

/** The table channel read as a resource: session, one audio frame per slot, later the reveal slots, then ready. */
export const TableSnapshotSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    frames: z.array(TableEventSchema).min(1).max(TABLE_SNAPSHOT_MAX_FRAMES),
  })
  .refine((snapshot) => endsWithReady(snapshot.frames), SNAPSHOT_ISSUE)
  // Two session frames could disagree about the role, and a reader that took the
  // first would read a different resource from one that took the last.
  .refine((snapshot) => snapshot.frames.filter((frame) => frame.event === 'session').length <= 1, {
    path: ['frames'],
    message: 'a snapshot describes one session',
  })
  .refine((snapshot) => oneRevealPictureWhileLive(snapshot.frames, tableIsLive(snapshot.frames)), PICTURE_ISSUE)
  .refine((snapshot) => aDeadResourceCarriesNoPrivateSlot(snapshot.frames, tableIsLive(snapshot.frames)), PRIVATE_SLOT_ISSUE)
  .refine((snapshot) => aDeadResourceShowsNothing(snapshot.frames, tableIsLive(snapshot.frames)), DEAD_ISSUE)
  // The projection rules above have already cleared this resource of anything it
  // could show; what is left is the contradiction itself, and an emitter that
  // builds it has confused two generations of the same link.
  .refine(
    (snapshot) => !snapshot.frames.some((frame) => frame.event === 'session') || tableIsLive(snapshot.frames),
    EXCLUSIVE_ISSUE,
  )
  // Gated on the same predicate the server gates it on: a dead resource has no
  // role, so the entitlement rule does not run over it and the rules above are
  // the ones that refuse it.
  .refine((snapshot) => {
    if (!tableIsLive(snapshot.frames)) return true
    const session = snapshot.frames.find((frame) => frame.event === 'session')
    return session === undefined || theRoleDecidesTheSlots(snapshot.frames, session.role)
  }, ROLE_ISSUE)
export type TableSnapshot = z.infer<typeof TableSnapshotSchema>

// ── The conversation family (1kg.2.4) ────────────────────────────────────────
// A conversation's identity and metadata: the index a sidebar is built from.
// The owner, the model-routing strategy, its alias and the catalog revision are
// never on the wire (owner decision D-9).

export const CONVERSATION_PAGE_MAX_ITEMS = 100
export const CONVERSATION_TITLE_MAX_CHARS = 200

/** A title as a request sends it: 1 to 200 characters once trimmed as the server
 * trims, held to one line, with no code point in `REFUSED_TEXT_CODE_POINTS` left
 * inside either — the one shared stored-text rule (lead ruling of 2026-09-21),
 * not a title-only list. Ruling A2-9 originally gave titles their own, narrower
 * `isRefusedInATitle`; agent-forge-harness-644 retired it, since a conversation
 * title is stored text like any other `isPlainText` refuses, and a second
 * opinion here could only drift from the first. The composition mirrors
 * `plainOneLine` (a cue's title and the like). The server stores it trimmed. */
const ConversationTitleRequestSchema = z
  .string()
  .refine(isWellFormedText, WELL_FORMED)
  .refine(
    (value) => {
      const length = codePointLength(trimWire(value))
      return length >= 1 && length <= CONVERSATION_TITLE_MAX_CHARS
    },
    { message: `a title is 1 to ${CONVERSATION_TITLE_MAX_CHARS} characters after trimming` },
  )
  .refine((value) => !LINE_BREAKS.some((mark) => trimWire(value).includes(mark)), {
    message: 'must be a single line',
  })
  .superRefine(refuseTrimmedPlainText)

/** One conversation's metadata. Every key is present; what a row never recorded
 * is `null`. Read it through `parseConversation`. */
export const ConversationSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  conversation_id: OpaqueIdSchema,
  campaign_id: OpaqueIdSchema.nullable(),
  // A response is read as stored: bounded, with no trim rule (ruling A2-9).
  title: text(1, CONVERSATION_TITLE_MAX_CHARS).nullable(),
  started_mode: ChatModeSchema.nullable(),
  created_at: TimestampSchema,
  updated_at: TimestampSchema.nullable(),
  archived_at: TimestampSchema.nullable(),
})
export type Conversation = z.infer<typeof ConversationSchema>

/** The owner's index, newest metadata first. No filter is echoed back. */
export const ConversationPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(ConversationSchema).max(CONVERSATION_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type ConversationPage = z.infer<typeof ConversationPageSchema>

/** `POST /conversations`. The server mints the id; there is no `command_id`
 * (ruling 2.4#5), so a retried create makes a second conversation. */
export const ConversationCreateRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      started_mode: ChatModeSchema,
      campaign_id: OpaqueIdSchema.nullish(),
      title: ConversationTitleRequestSchema.nullish(),
    })
    .refine((request) => request.campaign_id == null || request.started_mode === 'gm', {
      path: ['campaign_id'],
      message: 'a conversation inside a campaign is started in gm',
    }),
)
export type ConversationCreateRequest = z.infer<typeof ConversationCreateRequestSchema>

/** `PATCH /conversations/{id}`. At least one key, and none is nullable: moving a
 * conversation between campaigns, or unlinking one, is not in v1. */
export const ConversationPatchRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      title: ConversationTitleRequestSchema.optional(),
      archived: z.boolean().optional(),
      campaign_id: OpaqueIdSchema.optional(),
      started_mode: ChatModeSchema.optional(),
    })
    .refine(
      (patch) =>
        patch.title !== undefined ||
        patch.archived !== undefined ||
        patch.campaign_id !== undefined ||
        patch.started_mode !== undefined,
      { message: 'a patch names at least one of title, archived, campaign_id and started_mode' },
    ),
)
export type ConversationPatchRequest = z.infer<typeof ConversationPatchRequestSchema>

// ── Campaigns and seats (1kg.2.2) ────────────────────────────────────────────
// A GM's campaigns and the seats at their table (`/campaigns`), and an account's
// own side of it (`/seats`). No numeric account id is on the wire anywhere in
// this family (SEC-50(1)), and nothing on the account side carries an address, a
// campaign owner or a participant id (SEC-43, SEC-50(4)).

export const CAMPAIGN_PAGE_MAX_ITEMS = 50
export const CAMPAIGN_NAME_MAX_CHARS = 120
export const SEAT_ALIAS_MAX_CHARS = 40
export const EMAIL_MIN_CHARS = 3
export const EMAIL_MAX_CHARS = 254
export const PASSWORD_MAX_CHARS = 1024
/** 0013's CHECK on a campaign's tone line (bead cfx). */
export const CAMPAIGN_TONE_MAX_CHARS = 80
/** The most seats a campaign holds (SEC-50(3)): the bound on a card's seat count. */
export const CAMPAIGN_SEATS_MAX = 40
export const GAME_SYSTEMS = ['dnd5e'] as const
export const AVATAR_TONES = ['ember', 'gold'] as const
/** A card's one badge; no badge (`null`) means idle. */
export const CAMPAIGN_BADGES = ['live', 'ready'] as const
export const SEAT_STATUSES = [
  'open', 'offered', 'not_accepted', 'awaiting_confirmation', 'confirmed', 'removed',
] as const
export type SeatStatus = (typeof SEAT_STATUSES)[number]

/** `service/models.py`'s `_validate_email` rule, restated as the server restates
 * it (`is_email_shaped`): an `@` that is neither first nor last, and no U+0020. */
export function isEmailShaped(value: string): boolean {
  return value.includes('@') && !value.startsWith('@') && !value.endsWith('@') && !value.includes(' ')
}

/** Trimmed as the server trims, bounded in code points, and plain text: what is
 * stored is the trimmed value, so the rule reads that. */
function storedRequestText(min: number, max: number, what: string) {
  return z
    .string()
    .refine(isWellFormedText, WELL_FORMED)
    .refine(
      (value) => {
        const length = codePointLength(trimWire(value))
        return length >= min && length <= max
      },
      { message: `${what} is ${min} to ${max} characters after trimming` },
    )
    .superRefine(refuseTrimmedPlainText)
}

const CampaignNameRequestSchema = storedRequestText(1, CAMPAIGN_NAME_MAX_CHARS, 'a campaign name')
const CampaignToneRequestSchema = storedRequestText(1, CAMPAIGN_TONE_MAX_CHARS, 'a tone line')
/** A Material Symbols name: the server picks from a palette it may extend. */
const AvatarIconSchema = z.string().regex(/^[a-z0-9_]{1,40}$/)
const SeatAliasRequestSchema = storedRequestText(1, SEAT_ALIAS_MAX_CHARS, 'an alias')
const EmailAddressSchema = storedRequestText(EMAIL_MIN_CHARS, EMAIL_MAX_CHARS, 'an address').refine(
  (value) => isEmailShaped(trimWire(value)),
  { message: 'an address has an @ that is neither first nor last, and no space' },
)

/** One of the GM's campaigns. The owner is the session and never on the wire.
 * The tavern card's facts (bead cfx): `tone`, `game_system` and `concluded_at`
 * are the GM's; the avatar, `badge`, `seat_count`, `last_activity_at`,
 * `last_played_at` and `dormant` are derived by the server. */
export const CampaignSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  campaign_id: OpaqueIdSchema,
  name: text(1, CAMPAIGN_NAME_MAX_CHARS),
  created_at: TimestampSchema,
  updated_at: TimestampSchema,
  archived_at: TimestampSchema.nullable(),
  concluded_at: TimestampSchema.nullable(),
  tone: text(1, CAMPAIGN_TONE_MAX_CHARS).nullable(),
  game_system: z.enum(GAME_SYSTEMS),
  avatar_icon: AvatarIconSchema,
  avatar_tone: z.enum(AVATAR_TONES),
  badge: z.enum(CAMPAIGN_BADGES).nullable(),
  seat_count: z.number().int().min(0).max(CAMPAIGN_SEATS_MAX),
  last_activity_at: TimestampSchema,
  last_played_at: TimestampSchema.nullable(),
  dormant: z.boolean(),
})
export type Campaign = z.infer<typeof CampaignSchema>

export const CampaignPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(CampaignSchema).max(CAMPAIGN_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type CampaignPage = z.infer<typeof CampaignPageSchema>

/** `POST /campaigns`. No `command_id`: a retried create makes a second campaign.
 * Only a name is required; a tone line is optional (bead cfx). */
export const CampaignCreateRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    name: CampaignNameRequestSchema,
    tone: CampaignToneRequestSchema.nullish(),
  }),
)
export type CampaignCreateRequest = z.infer<typeof CampaignCreateRequestSchema>

/** `PATCH /campaigns/{id}`: rename, archive, restore, set or clear the tone line.
 * At least one key; `name` and `archived` are never null, and `tone: null` clears. */
export const CampaignPatchRequestSchema = refusingProtoKeys(
  z
    .strictObject({
      schema_version: z.literal(CONTRACT_VERSION),
      name: CampaignNameRequestSchema.optional(),
      archived: z.boolean().optional(),
      tone: CampaignToneRequestSchema.nullable().optional(),
    })
    .refine((patch) => patch.name !== undefined || patch.archived !== undefined || patch.tone !== undefined, {
      message: 'a patch names at least one of name, archived and tone',
    }),
)
export type CampaignPatchRequest = z.infer<typeof CampaignPatchRequestSchema>

/** A seat as its GM sees it: no account id (SEC-50(1)). */
export const SeatSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  participant_id: OpaqueIdSchema,
  alias: text(1, SEAT_ALIAS_MAX_CHARS),
  status: z.enum(SEAT_STATUSES),
  address: text(EMAIL_MIN_CHARS, EMAIL_MAX_CHARS).nullable(),
  created_at: TimestampSchema,
  offered_at: TimestampSchema.nullable(),
  offer_expires_at: TimestampSchema.nullable(),
  accepted_at: TimestampSchema.nullable(),
  confirmed_at: TimestampSchema.nullable(),
  removed_at: TimestampSchema.nullable(),
})
export type Seat = z.infer<typeof SeatSchema>

export const SeatPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(SeatSchema).max(CAMPAIGN_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type SeatPage = z.infer<typeof SeatPageSchema>

export const SeatCreateRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), alias: SeatAliasRequestSchema }),
)
export type SeatCreateRequest = z.infer<typeof SeatCreateRequestSchema>

/** An ADDRESS, never an account (SEC-50(1)); the answer is `204` whatever it holds. */
export const SeatOfferRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), email: EmailAddressSchema }),
)
export type SeatOfferRequest = z.infer<typeof SeatOfferRequestSchema>

/** SEC-40 operations confirm the current account password in the request body. */
const ReauthenticatedRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), password: text(1, PASSWORD_MAX_CHARS) }),
)
export const SeatRemoveRequestSchema = ReauthenticatedRequestSchema
export type SeatRemoveRequest = z.infer<typeof SeatRemoveRequestSchema>
export const CampaignDeleteRequestSchema = ReauthenticatedRequestSchema
export type CampaignDeleteRequest = z.infer<typeof CampaignDeleteRequestSchema>

/**
 * SEC-40: deleting a document, and its whole history, asks for the password
 * again. Only an archived document can be deleted. Never logged or echoed.
 */
export const DocumentDeleteRequestSchema = ReauthenticatedRequestSchema
export type DocumentDeleteRequest = z.infer<typeof DocumentDeleteRequestSchema>

/** An offer as its invitee sees it: the GM's own words and the dates (SEC-50(4)). */
export const SeatOfferSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  offer_id: OpaqueIdSchema,
  campaign_name: text(1, CAMPAIGN_NAME_MAX_CHARS),
  alias: text(1, SEAT_ALIAS_MAX_CHARS),
  offered_at: TimestampSchema,
  expires_at: TimestampSchema,
})
export type SeatOffer = z.infer<typeof SeatOfferSchema>

export const SeatOfferPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(SeatOfferSchema).max(CAMPAIGN_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type SeatOfferPage = z.infer<typeof SeatOfferPageSchema>

export const SeatDeclineRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), block: z.boolean() }),
)
export type SeatDeclineRequest = z.infer<typeof SeatDeclineRequestSchema>

/** One of the caller's own seats: the campaign's id, never the participant's (SEC-43).
 * Its card's facts are the table's alone (bead cfx): no seat count, no other
 * player and no signal of the GM's prep. */
export const PlayerSeatSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  campaign_id: OpaqueIdSchema,
  campaign_name: text(1, CAMPAIGN_NAME_MAX_CHARS),
  alias: text(1, SEAT_ALIAS_MAX_CHARS),
  accepted_at: TimestampSchema,
  confirmed: z.boolean(),
  tone: text(1, CAMPAIGN_TONE_MAX_CHARS).nullable(),
  game_system: z.enum(GAME_SYSTEMS),
  avatar_icon: AvatarIconSchema,
  avatar_tone: z.enum(AVATAR_TONES),
  concluded: z.boolean(),
  last_played_at: TimestampSchema.nullable(),
  live: z.boolean(),
})
export type PlayerSeat = z.infer<typeof PlayerSeatSchema>

export const PlayerSeatPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(PlayerSeatSchema).max(CAMPAIGN_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type PlayerSeatPage = z.infer<typeof PlayerSeatPageSchema>

// ── Named groups (btb) ───────────────────────────────────────────────────────
// A GM's named groups of seats (owner decision O-3; shared eligibility ADR ED-4,
// ED-12, ED-13, ED-15), under `/campaigns/{id}/groups`. A group's name and its
// members are GM-only: no table-side shape carries either, and the audience a
// table sees never names a group (ED-15, REVEAL-24). A group is a label, not an
// audience: whatever delivers to its members applies SEC-50(5) seat by seat.

/** 0019's CHECK on a group's name, and the server's `check_group_name` bound. */
export const GROUP_NAME_MAX_CHARS = 40
/** The server's `GROUPS_PER_CAMPAIGN_MAX`: one page holds every live group. */
export const GROUP_PAGE_MAX_ITEMS = 50

const GroupNameRequestSchema = storedRequestText(1, GROUP_NAME_MAX_CHARS, 'a group name')

/** A GM's named group of seats. `member_ids` are the seats in it that are not
 * removed, distinct, ascending by code point — including seats not yet
 * confirmed, so they are **not recipients** (SEC-50(5), A-27). No campaign id
 * and no removed state: a removed group is never listed, and never restored. */
export const GroupSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  group_id: OpaqueIdSchema,
  // A response is read as stored: bounded, with no trim rule.
  name: text(1, GROUP_NAME_MAX_CHARS),
  member_ids: z
    .array(OpaqueIdSchema)
    .max(CAMPAIGN_SEATS_MAX)
    .refine((ids) => new Set(ids).size === ids.length, { message: 'a group names each seat once' }),
  created_at: TimestampSchema,
  updated_at: TimestampSchema,
})
export type Group = z.infer<typeof GroupSchema>

/** The campaign's live groups, by the name's fold, then id. One page:
 * `next_cursor` is always `null` today, and stays a key so paging needs no bump. */
export const GroupPageSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(GroupSchema).max(GROUP_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})
export type GroupPage = z.infer<typeof GroupPageSchema>

/** `POST /campaigns/{id}/groups`: an empty group. Keyed, because live names are
 * unique: a repeat of the key answers the group it made, whatever name it sends. */
export const GroupCreateRequestSchema = refusingProtoKeys(
  z.strictObject({
    schema_version: z.literal(CONTRACT_VERSION),
    command_id: CommandIdSchema,
    name: GroupNameRequestSchema,
  }),
)
export type GroupCreateRequest = z.infer<typeof GroupCreateRequestSchema>

/** `PATCH /campaigns/{id}/groups/{group_id}`: a rename, and only that. Removal is
 * its own route and cannot be undone, so there is no archive. */
export const GroupPatchRequestSchema = refusingProtoKeys(
  z.strictObject({ schema_version: z.literal(CONTRACT_VERSION), name: GroupNameRequestSchema }),
)
export type GroupPatchRequest = z.infer<typeof GroupPatchRequestSchema>

/** `GET /campaigns/{id}/documents/{id}/link` (q156): the seat a character sheet
 * is linked to, or null. The link survives the seat's removal (AUD-16), so
 * `participant_id` may name a removed seat; `seat_active` says whether it is
 * live. GM-only, never on a table channel. Ids only: no alias, no document
 * content. */
export const CharacterSheetLinkSchema = z
  .object({
    schema_version: z.literal(CONTRACT_VERSION),
    document_id: OpaqueIdSchema,
    participant_id: OpaqueIdSchema.nullable(),
    seat_active: z.boolean(),
  })
  .refine((v) => v.participant_id !== null || !v.seat_active, {
    message: 'an unlinked sheet has no active seat',
  })
export type CharacterSheetLink = z.infer<typeof CharacterSheetLinkSchema>

/** Name → schema, in the order `contracts/workbench/v1/schemas.json` lists them. */
export const CONTRACT_SCHEMAS: Record<string, ZodType> = {
  Timestamp: TimestampSchema,
  ErrorBody: ErrorBodySchema,
  ToolInvocationRequest: ToolInvocationRequestSchema,
  ToolSuggestion: ToolSuggestionSchema,
  DocumentLink: DocumentLinkSchema,
  AssetRef: AssetRefSchema,
  ToolResult: ToolResultSchema,
  ToolInvocation: ToolInvocationSchema,
  DocumentVersion: DocumentVersionSchema,
  Document: DocumentSchema,
  DocumentVersionSnapshot: DocumentVersionSnapshotSchema,
  DocumentHistoryPage: DocumentHistoryPageSchema,
  FieldPatchRequest: FieldPatchRequestSchema,
  DocumentCreateRequest: DocumentCreateRequestSchema,
  RestoreRequest: RestoreRequestSchema,
  BibliographyAttachRequest: BibliographyAttachRequestSchema,
  DocumentDeleteRequest: DocumentDeleteRequestSchema,
  CampaignDeleteRequest: CampaignDeleteRequestSchema,
  EditRequest: EditRequestSchema,
  EditRetryRequest: EditRetryRequestSchema,
  EditInvocation: EditInvocationSchema,
  LibraryQuery: LibraryQuerySchema,
  LibraryPage: LibraryPageSchema,
  TimelineEntry: TimelineEntrySchema,
  TimelinePage: TimelinePageSchema,
  AssetCreateRequest: AssetCreateRequestSchema,
  Asset: AssetSchema,
  TableAssetRef: TableAssetRefSchema,
  Cue: CueSchema,
  CueCreateRequest: CueCreateRequestSchema,
  CueAttachRequest: CueAttachRequestSchema,
  ImageAttachRequest: ImageAttachRequestSchema,
  CueRenameRequest: CueRenameRequestSchema,
  CueListQuery: CueListQuerySchema,
  CuePage: CuePageSchema,
  CuePlayRequest: CuePlayRequestSchema,
  CueStopRequest: CueStopRequestSchema,
  AudioSettingsRequest: AudioSettingsRequestSchema,
  AudioSettingsAnswer: AudioSettingsAnswerSchema,
  TablePresenceRequest: TablePresenceRequestSchema,
  TablePresenceRegistration: TablePresenceRegistrationSchema,
  TableSession: TableSessionSchema,
  TableSessionRequest: TableSessionRequestSchema,
  TableSessionAnswer: TableSessionAnswerSchema,
  ScreenMintRequest: ScreenMintRequestSchema,
  ScreenMintAnswer: ScreenMintAnswerSchema,
  TableLeaveRequest: TableLeaveRequestSchema,
  TableIdentity: TableIdentitySchema,
  TableSnapshotQuery: TableSnapshotQuerySchema,
  Capabilities: CapabilitiesSchema,
  RevealAudience: RevealAudienceSchema,
  RevealSlotRef: RevealSlotRefSchema,
  RevealRequest: RevealRequestSchema,
  PlayerDocumentCopyRequest: PlayerDocumentCopyRequestSchema,
  PlayerDocumentCopy: PlayerDocumentCopySchema,
  RevealStopRequest: RevealStopRequestSchema,
  RevealLive: RevealLiveSchema,
  RevealState: RevealStateSchema,
  RevealAnswer: RevealAnswerSchema,
  TableProjection: TableProjectionSchema,
  GmEvent: GmEventSchema,
  TableEvent: TableEventSchema,
  GmSnapshot: GmSnapshotSchema,
  TableSnapshot: TableSnapshotSchema,
  Conversation: ConversationSchema,
  ConversationPage: ConversationPageSchema,
  ConversationCreateRequest: ConversationCreateRequestSchema,
  ConversationPatchRequest: ConversationPatchRequestSchema,
  Campaign: CampaignSchema,
  CampaignPage: CampaignPageSchema,
  CampaignCreateRequest: CampaignCreateRequestSchema,
  CampaignPatchRequest: CampaignPatchRequestSchema,
  Seat: SeatSchema,
  SeatPage: SeatPageSchema,
  SeatCreateRequest: SeatCreateRequestSchema,
  SeatOfferRequest: SeatOfferRequestSchema,
  SeatRemoveRequest: SeatRemoveRequestSchema,
  SeatOffer: SeatOfferSchema,
  SeatOfferPage: SeatOfferPageSchema,
  SeatDeclineRequest: SeatDeclineRequestSchema,
  PlayerSeat: PlayerSeatSchema,
  PlayerSeatPage: PlayerSeatPageSchema,
  Group: GroupSchema,
  GroupPage: GroupPageSchema,
  GroupCreateRequest: GroupCreateRequestSchema,
  GroupPatchRequest: GroupPatchRequestSchema,
  CharacterSheetLink: CharacterSheetLinkSchema,
}

// ── Forward-version behaviour ────────────────────────────────────────────────

/**
 * What a client does with a payload it cannot use. `newer_schema` and
 * `unknown_kind` are expected after a rollback or with a stale bundle, and
 * render the neutral "made by a newer version" placeholder (RAIL-24).
 * `invalid` renders the same placeholder but is a bug worth counting.
 */
export type UnknownReason = 'newer_schema' | 'unknown_kind' | 'invalid'

export type Parsed<T> = { kind: 'ok'; value: T } | { kind: 'unknown'; reason: UnknownReason }

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** A version is an integral number; `1.5` and `'2'` are not. */
function versionNamed(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) ? value : null
}

/** Whether the payload's own `schema_version` — or its embedded invocation's, the
 * one other versioned object an entry holds — is beyond this client. A version
 * anywhere deeper is content, not a version. */
function namesNewerVersion(raw: unknown): boolean {
  if (!isRecord(raw)) return false
  const invocation = isRecord(raw.invocation) ? raw.invocation : null
  return [raw.schema_version, invocation?.schema_version].some((value) => {
    const version = versionNamed(value)
    return version !== null && version > CONTRACT_VERSION
  })
}

/** The value at a path into nested records, or `undefined`. */
function at(raw: unknown, path: readonly string[]): unknown {
  let node = raw
  for (const key of path) {
    if (!isRecord(node)) return undefined
    node = node[key]
  }
  return node
}

/** A path segment meaning "fan out over this array". `at` walks records only —
 * `isRecord` excludes arrays by construction — so a discriminator nested inside a
 * list, as `content_kind` is inside a snapshot frame's `slots`, is unreachable
 * without it. A kind unknown in ANY element makes the frame unknown, which is the
 * fail-safe direction and matches how an unknown card kind already makes a whole
 * ToolResult unknown. No object-only path contains it, so none changes behaviour. */
const ARRAY_SEGMENT = '[]'

function hasUnknownKind(raw: unknown, path: readonly string[], known: readonly string[]): boolean {
  const fanOut = path.indexOf(ARRAY_SEGMENT)
  if (fanOut >= 0) {
    const node = at(raw, path.slice(0, fanOut))
    return Array.isArray(node) && node.some((item) => hasUnknownKind(item, path.slice(fanOut + 1), known))
  }
  const value = at(raw, path)
  return typeof value === 'string' && !known.includes(value)
}

/** Every discriminator a result carries: its kind and, for a card, the card kind. */
export const RESULT_DISCRIMINATORS: ReadonlyArray<[readonly string[], readonly string[]]> = [
  [['result_kind'], RESULT_KINDS],
  [['card', 'card_kind'], CARD_KINDS],
]

/** Every discriminator an entry carries. A value this client does not know at
 * any of them reads as "made by a newer version", never as damage. */
export const ENTRY_DISCRIMINATORS: ReadonlyArray<[readonly string[], readonly string[]]> = [
  [['entry_kind'], ENTRY_KINDS],
  ...RESULT_DISCRIMINATORS.map(([path, known]): [readonly string[], readonly string[]] => [['invocation', 'result', ...path], known]),
  [['invocation', 'result', 'outcome'], EDIT_OUTCOMES],
  [['scope', 'kind'], EDIT_SCOPE_KINDS],
  [['instruction', 'kind'], EDIT_INSTRUCTION_KINDS],
]

function hasAnyUnknownKind(raw: unknown, discriminators: ReadonlyArray<[readonly string[], readonly string[]]>): boolean {
  return discriminators.some(([path, known]) => hasUnknownKind(raw, path, known))
}

export function parseToolInvocation(raw: unknown): Parsed<ToolInvocation> {
  if (namesNewerVersion(raw)) return { kind: 'unknown', reason: 'newer_schema' }
  if (isRecord(raw) && hasAnyUnknownKind(raw.result, RESULT_DISCRIMINATORS)) return { kind: 'unknown', reason: 'unknown_kind' }
  const result = ToolInvocationSchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : { kind: 'unknown', reason: 'invalid' }
}

export function parseToolResult(raw: unknown): Parsed<ToolResult> {
  if (hasAnyUnknownKind(raw, RESULT_DISCRIMINATORS)) return { kind: 'unknown', reason: 'unknown_kind' }
  const result = ToolResultSchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : { kind: 'unknown', reason: 'invalid' }
}

/** How the canvas reads a document. A type, or a version of a type's field
 * definitions, that this client does not know is a placeholder state — never an
 * NPC by default, which is what the handoff's registry fallback did (X-8). */
export function parseDocument(raw: unknown): Parsed<Document> {
  if (namesNewerVersion(raw)) return { kind: 'unknown', reason: 'newer_schema' }
  if (hasUnknownKind(raw, ['type'], DOCUMENT_TYPE_IDS)) return { kind: 'unknown', reason: 'unknown_kind' }
  if (isRecord(raw) && typeof raw.type === 'string') {
    const version = versionNamed(raw.type_version)
    if (version !== null && version > DOC_TYPE_VERSION[raw.type as DocumentTypeId]) return { kind: 'unknown', reason: 'newer_schema' }
  }
  const result = DocumentSchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : { kind: 'unknown', reason: 'invalid' }
}

export const GM_EVENT_DISCRIMINATORS: ReadonlyArray<[readonly string[], readonly string[]]> = [
  [['event'], GM_EVENT_KINDS],
  ...RESULT_DISCRIMINATORS.map(([path, known]): [readonly string[], readonly string[]] => [['invocation', 'result', ...path], known]),
  [['invocation', 'result', 'outcome'], EDIT_OUTCOMES],
]
/** ADR 7.4: reserving `content_kind` buys a v1 table client a neutral placeholder
 * for a future kind instead of a parse failure — but only where the client can
 * see it. Both frames that carry a projection need an entry: the incremental
 * `slot` frame, and the `snapshot` frame, whose content sits behind an array and
 * is the path a future kind actually arrives on, since every stream opens with a
 * snapshot and every reconnect takes a fresh one (RT-4).
 * `RevealState.slots[].slot.audience` needs none: only `content_kind` reserves
 * future members, AUD-2/ED-10 fix the audience vocabulary, and lifting ED-14 is
 * already a wire amendment. */
const TABLE_EVENT_DISCRIMINATORS: ReadonlyArray<[readonly string[], readonly string[]]> = [
  [['event'], TABLE_EVENT_KINDS],
  [['content', 'content_kind'], CONTENT_KINDS],
  [['slots', ARRAY_SEGMENT, 'content', 'content_kind'], CONTENT_KINDS],
]

/** How a GM channel reads a frame: a kind this client does not know — `snapshot`
 * and `slot` until the reveal family lands, anything newer after — is a
 * placeholder, never a crash; the stream carries on with the next frame. */
export function parseGmEvent(raw: unknown): Parsed<GmEvent> {
  if (namesNewerVersion(raw)) return { kind: 'unknown', reason: 'newer_schema' }
  if (hasAnyUnknownKind(raw, GM_EVENT_DISCRIMINATORS)) return { kind: 'unknown', reason: 'unknown_kind' }
  const result = GmEventSchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : { kind: 'unknown', reason: 'invalid' }
}

/** One entry of a `snapshot` frame, read on its own. An entry this client cannot
 * use keeps its slot name and its sequence when those parse, so one unreadable
 * entry does not discard the readable table slot beside it. */
export type TableSlotRead =
  | { kind: 'ok'; value: TableSlot }
  | { kind: 'unknown'; reason: UnknownReason; slot: TableSlotName | null; seq: number | null }

/**
 * One table frame, read. Decision X-4: what a table client cannot read, it
 * **blanks** — so the placeholder has to say *which* region to blank and which
 * mark to advance, or the natural implementation skips the frame and the page
 * keeps showing what the GM believes is gone.
 *
 * This is not a future-version problem only. The client checks a projection key
 * against its OWN copy of the field definitions, so a server one deploy ahead of
 * a table bundle — a type gained a revealable field, "no bump" by the versioning
 * table — makes the frame unreadable today.
 */
export type TableFrame =
  | { kind: 'ok'; value: TableEvent }
  | {
      kind: 'unknown'
      reason: UnknownReason
      /** The region a `slot` frame names, when it parses; `null` otherwise. */
      slot: TableSlotName | null
      /** That frame's sequence, when it parses; `null` otherwise. */
      seq: number | null
      /** Per-entry results for a `snapshot` frame; `null` for any other kind. */
      slots: TableSlotRead[] | null
    }

const TableSlotNameSchema = z.enum(TABLE_SLOT_NAMES)

/** What is still readable about a frame or an entry this client cannot use. */
function readableMarks(raw: unknown): { slot: TableSlotName | null; seq: number | null } {
  if (!isRecord(raw)) return { slot: null, seq: null }
  const slot = TableSlotNameSchema.safeParse(raw.slot)
  const seq = SlotSequenceSchema.safeParse(raw.seq)
  return { slot: slot.success ? slot.data : null, seq: seq.success ? seq.data : null }
}

function parseTableSlot(raw: unknown): TableSlotRead {
  const result = TableSlotSchema.safeParse(raw)
  if (result.success) return { kind: 'ok', value: result.data }
  const reason: UnknownReason = hasUnknownKind(raw, ['content', 'content_kind'], CONTENT_KINDS) ? 'unknown_kind' : 'invalid'
  return { kind: 'unknown', reason, ...readableMarks(raw) }
}

/** The same for a table channel, keeping whatever is readable (X-4). */
export function parseTableEvent(raw: unknown): TableFrame {
  const unreadable = (reason: UnknownReason): TableFrame => ({
    kind: 'unknown',
    reason,
    ...readableMarks(raw),
    slots: isRecord(raw) && raw.event === 'snapshot' && Array.isArray(raw.slots) ? raw.slots.map(parseTableSlot) : null,
  })
  if (namesNewerVersion(raw)) return unreadable('newer_schema')
  if (hasAnyUnknownKind(raw, TABLE_EVENT_DISCRIMINATORS)) return unreadable('unknown_kind')
  const result = TableEventSchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : unreadable('invalid')
}

export interface ReadSnapshot<F> {
  /** One item per frame the server sent, none dropped; the last is `ready`. */
  frames: F[]
}

const SnapshotEnvelopeSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  frames: z.array(z.unknown()).min(1).max(GM_SNAPSHOT_MAX_FRAMES),
})

/** ADR RT-4, REVEAL-13: a snapshot is COMPLETE before `ready`, so a live channel
 * carries exactly one reveal picture and a channel with no live session carries
 * none. The reader applies it too, not only the emitter: a GM tab whose picture
 * failed to build would otherwise read `ok`, find no `snapshot` frame and render
 * "nothing revealed" while the table shows a dossier — the one state REVEAL-13
 * forbids. Counted on the RAW `event` values, so a picture this client cannot
 * parse, or one from a newer server, still counts as a picture. */
function oneRevealPictureRead(frames: readonly unknown[], live: boolean): boolean {
  const pictures = frames.filter((item) => isRecord(item) && item.event === 'snapshot').length
  return pictures === (live ? 1 : 0)
}

/** `tableIsLive` on RAW values: the same two facts, read the same way. A table
 * resource is live when it carries a `session` frame and NO `inactive` frame,
 * whatever the order and however often either is repeated (TABLE-9). */
function tableIsLiveRead(frames: readonly unknown[]): boolean {
  return (
    frames.some((item) => isRecord(item) && item.event === 'session') &&
    !frames.some((item) => isRecord(item) && item.event === 'inactive')
  )
}

/** REVEAL-17 and AE-51 where the READER is, the twin of the schema's two
 * dead-resource clauses and of its mutual-exclusion clause — because a rule the
 * emitter obeys and the reader does not is a rule a page cannot build on.
 * `docs/workbench-wire-contract.md` tells `1kg.7.4` to blank a slot it cannot
 * read; without this, `parseTableSnapshot` answered `ok` for
 * `[inactive, slot(mine, <a projection>), ready]` with the projection intact,
 * and the page had nothing to blank. Read on the RAW values, as
 * `oneRevealPictureRead` is, so a frame this bundle cannot parse still counts.
 * An EMPTY `table` slot frame is the permitted half and still reads. */
function aDeadTableShowsNothingRead(frames: readonly unknown[], live: boolean): boolean {
  if (live) return true
  // Not live but carrying a session frame is the contradiction itself: an
  // emitter holding two generations of one link (SEC-9, TABLE-13).
  if (frames.some((item) => isRecord(item) && item.event === 'session')) return false
  return !frames.some(
    (item) =>
      isRecord(item) &&
      item.event === 'slot' &&
      // `content` absent is a frame that shows nothing, and it becomes one
      // placeholder on its own; only a projection that is actually there counts.
      (item.slot === 'mine' || (item.content !== null && item.content !== undefined)),
  )
}

function parseSnapshot<F>(
  raw: unknown,
  frame: (item: unknown) => F,
  complete: (frames: readonly unknown[]) => boolean,
): Parsed<ReadSnapshot<F>> {
  if (isRecord(raw)) {
    const version = versionNamed(raw.schema_version)
    if (version !== null && version > CONTRACT_VERSION) return { kind: 'unknown', reason: 'newer_schema' }
  }
  const envelope = SnapshotEnvelopeSchema.safeParse(raw)
  if (!envelope.success) return { kind: 'unknown', reason: 'invalid' }
  const last = envelope.data.frames[envelope.data.frames.length - 1]
  if (!isRecord(last) || last.event !== 'ready') return { kind: 'unknown', reason: 'invalid' }
  if (!complete(envelope.data.frames)) return { kind: 'unknown', reason: 'invalid' }
  return { kind: 'ok', value: { frames: envelope.data.frames.map(frame) } }
}

/** How a channel reads its snapshot: the envelope strictly, each frame on its own,
 * so one frame from a newer server becomes one placeholder (ADR RT-4). */
export function parseGmSnapshot(raw: unknown): Parsed<ReadSnapshot<Parsed<GmEvent>>> {
  return parseSnapshot(raw, parseGmEvent, (frames) =>
    oneRevealPictureRead(
      frames,
      frames.some(
        (item) => isRecord(item) && item.event === 'session' && isRecord(item.session) && item.session.state === 'live',
      ),
    ),
  )
}

export function parseTableSnapshot(raw: unknown): Parsed<ReadSnapshot<TableFrame>> {
  return parseSnapshot(raw, parseTableEvent, (frames) => {
    // Liveness computed once and handed to both rules, as `_complete` does.
    const live = tableIsLiveRead(frames)
    return oneRevealPictureRead(frames, live) && aDeadTableShowsNothingRead(frames, live)
  })
}

/**
 * One slot in a thread. An entry this client cannot use still keeps its place
 * and, when it is readable, its id — so the rest of the thread renders around
 * one placeholder (AE-43). A server-sent `opaque` entry is `ok`: it is a valid
 * entry whose meaning is "placeholder".
 */
export type TimelineItem =
  | { kind: 'ok'; value: TimelineEntry }
  | { kind: 'unknown'; reason: UnknownReason; entry_id: string | null }

export function parseTimelineEntry(raw: unknown): TimelineItem {
  const id = isRecord(raw) ? OpaqueIdSchema.safeParse(raw.entry_id) : null
  const entry_id = id?.success ? id.data : null
  if (namesNewerVersion(raw)) return { kind: 'unknown', reason: 'newer_schema', entry_id }
  if (hasAnyUnknownKind(raw, ENTRY_DISCRIMINATORS)) return { kind: 'unknown', reason: 'unknown_kind', entry_id }
  const result = TimelineEntrySchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : { kind: 'unknown', reason: 'invalid', entry_id }
}

export interface ReadTimelinePage {
  conversation_id: string
  /** Newest first, one item per entry the server sent, none dropped. */
  items: TimelineItem[]
  next_cursor: string | null
}

const TimelineEnvelopeSchema = z.object({
  ...pageEnvelope,
  items: z.array(z.unknown()).max(TIMELINE_PAGE_MAX_ITEMS),
})

/** How a component reads a page: the envelope strictly, each entry on its own,
 * so one entry from a newer server cannot take the thread down with it. */
export function parseTimelinePage(raw: unknown): Parsed<ReadTimelinePage> {
  if (isRecord(raw)) {
    const version = versionNamed(raw.schema_version)
    if (version !== null && version > CONTRACT_VERSION) return { kind: 'unknown', reason: 'newer_schema' }
  }
  const envelope = TimelineEnvelopeSchema.safeParse(raw)
  if (!envelope.success) return { kind: 'unknown', reason: 'invalid' }
  const { conversation_id, items, next_cursor } = envelope.data
  return { kind: 'ok', value: { conversation_id, items: items.map(parseTimelineEntry), next_cursor } }
}

/** How the sidebar reads one conversation: a newer version is the future, never
 * damage, and what a newer server adds is stripped before a component sees it. */
export function parseConversation(raw: unknown): Parsed<Conversation> {
  if (namesNewerVersion(raw)) return { kind: 'unknown', reason: 'newer_schema' }
  const result = ConversationSchema.safeParse(raw)
  return result.success ? { kind: 'ok', value: result.data } : { kind: 'unknown', reason: 'invalid' }
}

export interface ReadConversationPage {
  /** Newest metadata first, one item per conversation the server sent, none dropped. */
  items: Parsed<Conversation>[]
  next_cursor: string | null
}

const ConversationEnvelopeSchema = z.object({
  schema_version: z.literal(CONTRACT_VERSION),
  items: z.array(z.unknown()).max(CONVERSATION_PAGE_MAX_ITEMS),
  next_cursor: CursorSchema.nullable(),
})

/** How the sidebar reads a page of the index: the envelope strictly, each
 * conversation on its own, so one row from a newer server cannot empty the list. */
export function parseConversationPage(raw: unknown): Parsed<ReadConversationPage> {
  if (isRecord(raw)) {
    const version = versionNamed(raw.schema_version)
    if (version !== null && version > CONTRACT_VERSION) return { kind: 'unknown', reason: 'newer_schema' }
  }
  const envelope = ConversationEnvelopeSchema.safeParse(raw)
  if (!envelope.success) return { kind: 'unknown', reason: 'invalid' }
  const { items, next_cursor } = envelope.data
  return { kind: 'ok', value: { items: items.map(parseConversation), next_cursor } }
}

// ── One reader for every error shape ─────────────────────────────────────────

export type ErrorRead =
  | { kind: 'workbench'; info: ErrorInfo }
  /** A legacy route: `detail` is a sentence. */
  | { kind: 'legacy'; message: string }
  /** FastAPI's own 422: the request fields at fault, in order, without duplicates. */
  | { kind: 'validation'; fields: string[] }
  | { kind: 'unreadable' }

export function readErrorBody(body: unknown): ErrorRead {
  if (!isRecord(body)) return { kind: 'unreadable' }
  const { detail } = body
  if (typeof detail === 'string') return { kind: 'legacy', message: detail }

  if (Array.isArray(detail)) {
    const fields: string[] = []
    for (const item of detail) {
      if (!isRecord(item) || !Array.isArray(item.loc)) return { kind: 'unreadable' }
      const field = item.loc.filter((part) => typeof part === 'string' && part !== 'body').pop()
      if (typeof field === 'string' && !fields.includes(field)) fields.push(field)
    }
    return { kind: 'validation', fields }
  }

  const info = ErrorInfoSchema.safeParse(detail)
  return info.success ? { kind: 'workbench', info: info.data } : { kind: 'unreadable' }
}
