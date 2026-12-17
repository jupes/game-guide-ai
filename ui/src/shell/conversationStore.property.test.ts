import { describe, it, expect } from 'vitest'
import fc from 'fast-check'
import { deriveConversationTitle } from './conversationStore'

// Walk UTF-16 code units by hand instead of String#isWellFormed, whose lib
// typing is not available in this project's tsconfig.
function isWellFormed(value: string): boolean {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i)
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = value.charCodeAt(i + 1)
      if (!(next >= 0xdc00 && next <= 0xdfff)) return false
      i++
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return false
    }
  }
  return true
}

const fallbackTitle = deriveConversationTitle('')

const markdownToken = fc.oneof(
  fc.constantFrom(
    '*', '**', '_', '__', '`', '#', '>', '~', '~~',
    '\n', '\r\n', '\t', ' ', '  ',
    '\u{1F600}', '\u{10005}', 'é', 'a', 'b', 'word',
  ),
  fc.string({ unit: 'grapheme', maxLength: 3 }),
)

const promptArb = fc.array(markdownToken, { maxLength: 80 }).map((parts) => parts.join(''))

// Prompts with only whitespace, control characters or markdown markers have
// nothing left to show, so they should fall back to the default title.
function hasNothingButMarkers(prompt: string): boolean {
  const remaining = prompt
    .replace(/\*|`|~~|_{2,}/g, '')
    .replace(/[\s\p{Cc}#>]/gu, '')
  return remaining === ''
}

const controlOrLineBreak = /[\p{Cc}\p{Zl}\p{Zp}]/u

describe('deriveConversationTitle properties', () => {
  it('P1: produces a non-empty title, falling back for marker-only prompts', () => {
    fc.assert(
      fc.property(promptArb, (prompt) => {
        const title = deriveConversationTitle(prompt)
        expect(title.length).toBeGreaterThan(0)
        if (hasNothingButMarkers(prompt)) {
          expect(title).toBe(fallbackTitle)
        }
      }),
      { numRuns: 200 },
    )
  })

  it('P2: keeps well-formed Unicode well-formed', () => {
    fc.assert(
      fc.property(promptArb, (prompt) => {
        fc.pre(isWellFormed(prompt))
        const title = deriveConversationTitle(prompt)
        expect(isWellFormed(title)).toBe(true)
      }),
      { numRuns: 200 },
    )
  })

  it('P3: stays on one line with no control characters', () => {
    fc.assert(
      fc.property(promptArb, (prompt) => {
        const title = deriveConversationTitle(prompt)
        expect(title).not.toMatch(controlOrLineBreak)
      }),
      { numRuns: 200 },
    )
  })

  it('P4: is at most 40 code points, trimmed, with single spaces', () => {
    fc.assert(
      fc.property(promptArb, (prompt) => {
        const title = deriveConversationTitle(prompt)
        expect([...title].length).toBeLessThanOrEqual(40)
        expect(title).toBe(title.trim())
        expect(title).not.toContain('  ')
      }),
      { numRuns: 200 },
    )
  })

  it('P5: drops markdown emphasis markers and leading heading or quote markers', () => {
    fc.assert(
      fc.property(promptArb, (prompt) => {
        const title = deriveConversationTitle(prompt)
        for (const marker of ['**', '__', '`', '~~']) {
          expect(title).not.toContain(marker)
        }
        expect(title.startsWith('#')).toBe(false)
        expect(title.startsWith('>')).toBe(false)
      }),
      { numRuns: 200 },
    )
  })

  it('P6: is idempotent', () => {
    fc.assert(
      fc.property(promptArb, (prompt) => {
        const title = deriveConversationTitle(prompt)
        expect(deriveConversationTitle(title)).toBe(title)
      }),
      { numRuns: 200 },
    )
  })

  it('P7: leaves plain ASCII prose of at most 40 characters untouched', () => {
    const alphanumeric = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'.split('')
    const proseArb = fc
      .array(
        fc.string({ unit: fc.constantFrom(...alphanumeric), minLength: 1, maxLength: 8 }),
        { minLength: 1, maxLength: 4 },
      )
      .map((words) => words.join(' '))
    fc.assert(
      fc.property(proseArb, (prompt) => {
        expect(deriveConversationTitle(prompt)).toBe(prompt.trim())
      }),
      { numRuns: 200 },
    )
  })
})

describe('deriveConversationTitle examples', () => {
  it('removes markdown emphasis instead of showing it literally', () => {
    expect(deriveConversationTitle('**Bold** question about goblins and dragons'))
      .toBe('Bold question about goblins and dragons')
  })

  it('collapses line breaks into a single space', () => {
    expect(deriveConversationTitle('line one\nline two')).toBe('line one line two')
  })

  it('removes a marker that only forms once another is removed', () => {
    expect(deriveConversationTitle('~__~struck~__~ through')).toBe('struck through')
    expect(deriveConversationTitle('snake_case stays')).toBe('snake_case stays')
  })

  it('cuts on code points so astral characters are not split', () => {
    const prompt = 'a'.repeat(39) + '\u{1F600}x'
    expect(deriveConversationTitle(prompt)).toBe('a'.repeat(39) + '\u{1F600}')
  })
})
