/** Browser-scoped choices sent with an ordinary chat request. */

export const RESPONSE_PREFERENCES_KEY = 'game-guide-ai:response-preferences:v1'

export const RESPONSE_PREFERENCE_FIELDS = {
  verbosity: {
    label: 'Answer length',
    options: [
      { value: 'default', label: 'Default' },
      { value: 'concise', label: 'Concise' },
      { value: 'detailed', label: 'Detailed' },
    ],
  },
  rules_citations: {
    label: 'Citation placement',
    options: [
      { value: 'default', label: 'Default' },
      { value: 'citation_forward', label: 'Cite early' },
    ],
  },
  stat_block_format: {
    label: 'Stat block layout',
    options: [
      { value: 'default', label: 'Default' },
      { value: 'compact', label: 'Compact' },
      { value: 'expanded', label: 'Expanded' },
    ],
  },
  tone: {
    label: 'Tone',
    options: [
      { value: 'default', label: 'Default' },
      { value: 'warm', label: 'Warm' },
      { value: 'dramatic', label: 'Dramatic' },
    ],
  },
} as const

type Fields = typeof RESPONSE_PREFERENCE_FIELDS
export type ResponsePreferenceField = keyof Fields
export type ResponsePreferences = {
  [Field in ResponsePreferenceField]: Fields[Field]['options'][number]['value']
}

export const DEFAULT_RESPONSE_PREFERENCES: Readonly<ResponsePreferences> = Object.freeze({
  verbosity: 'default',
  rules_citations: 'default',
  stat_block_format: 'default',
  tone: 'default',
})

let temporaryPreferences: Readonly<ResponsePreferences> | null = null

function boundedChoice<T extends string>(options: readonly { value: T }[], candidate: unknown): T | 'default' {
  return options.find(({ value }) => value === candidate)?.value ?? 'default'
}

export function normalizeResponsePreferences(stored: unknown): ResponsePreferences {
  const fields: Record<string, unknown> =
    stored !== null && typeof stored === 'object' && !Array.isArray(stored) ? stored as Record<string, unknown> : {}
  return {
    verbosity: boundedChoice(RESPONSE_PREFERENCE_FIELDS.verbosity.options, fields.verbosity),
    rules_citations: boundedChoice(RESPONSE_PREFERENCE_FIELDS.rules_citations.options, fields.rules_citations),
    stat_block_format: boundedChoice(RESPONSE_PREFERENCE_FIELDS.stat_block_format.options, fields.stat_block_format),
    tone: boundedChoice(RESPONSE_PREFERENCE_FIELDS.tone.options, fields.tone),
  }
}

export function readResponsePreferences(): Readonly<ResponsePreferences> {
  if (temporaryPreferences !== null) return temporaryPreferences
  try {
    const stored = localStorage.getItem(RESPONSE_PREFERENCES_KEY)
    if (stored !== null) return normalizeResponsePreferences(JSON.parse(stored))
  } catch {
    // Invalid or unavailable storage uses the browser defaults.
  }
  return DEFAULT_RESPONSE_PREFERENCES
}

export function saveResponsePreferences(preferences: Readonly<ResponsePreferences>): boolean {
  const canonical = normalizeResponsePreferences(preferences)
  try {
    localStorage.setItem(RESPONSE_PREFERENCES_KEY, JSON.stringify(canonical))
    temporaryPreferences = null
    return true
  } catch {
    // Chat can keep using the selection until the tab reloads.
    temporaryPreferences = canonical
    return false
  }
}

export function clearTemporaryResponsePreferences(): void {
  temporaryPreferences = null
}

export function preferredStatBlockDensity(fallback: 'default' | 'compact'): 'default' | 'compact' {
  const format = readResponsePreferences().stat_block_format
  if (format === 'default') return fallback
  return format === 'expanded' ? 'default' : 'compact'
}
