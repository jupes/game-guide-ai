import { describe, expect, it } from 'vitest'
import { buildPrivateDocumentExport } from './documentExport'
import { documentFixture } from './documentFixtures'

const DAY = new Date(2026, 10, 28, 8)

describe('private document exports', () => {
  it('includes only typed saved content and version metadata in JSON', () => {
    const doc = documentFixture('npc')
    const file = buildPrivateDocumentExport(doc, '.. / Côte: Harbour <>', 'json', DAY)
    expect(file.filename).toBe('cote-harbour-sister-ondrey-vashe-gm-20261128.json')
    expect(JSON.parse(file.content)).toEqual({
      schema_version: 1, type: 'npc', type_version: doc.type_version,
      version: { number: doc.version.number, author: doc.version.author, created_at: doc.version.created_at },
      data: { ...doc.data, portrait: { media_type: 'image', alt: 'A grey-robed woman at a harbour rail', width: 416, height: 528 } },
    })
    expect(file.content).not.toContain('ast_ondrey')
    expect(file.content).not.toContain(doc.campaign_id)
    expect(file.content).not.toContain(doc.document_id)
  })

  it('keeps a GM-only banner and readable sections for structured fields', () => {
    const file = buildPrivateDocumentExport(documentFixture('statblock'), '海岸', 'markdown', DAY)
    expect(file.filename).toBe('document-the-long-winded-gm-20261128.md')
    expect(file.content.startsWith('GM ONLY — contains secrets\n\n# The Long\\-Winded')).toBe(true)
    expect(file.content).toContain('- Strength 18')
    expect(file.content).not.toContain('- Intelligence 0')
    expect(file.content).toContain('### Brine Lash')
    expect(file.content).toContain('## Legendary actions')
  })

  it('neutralizes remote references in both formats without removing other prose', () => {
    const doc = documentFixture('npc')
    const notes = 'Meet at dusk. ![remote](https://example.invalid/pixel) <img src="//example.invalid/img">\n'
      + 'Read [this][ref] or www.example.invalid\n[ref]: https://example.invalid/ref\n# A literal heading'
    const saved = { ...doc, data: { ...doc.data, notes } }
    for (const format of ['markdown', 'json'] as const) {
      const { content } = buildPrivateDocumentExport(saved, 'Home', format, DAY)
      expect(content).toContain('Meet at dusk')
      expect(content).not.toMatch(/https:\/\/|\/\/example|!\[|<img|\]\[|\]:|www\./i)
    }
    expect(buildPrivateDocumentExport(saved, 'Home', 'markdown', DAY).content).toContain('\\# A literal heading')
  })
})
