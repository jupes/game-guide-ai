import { ABILITY_KEYS, type Abilities, type AssetRef, type Document, type Entry, type FieldValue } from './contracts'
import { ABILITY_LABELS, documentFieldReads } from './documentFields'
import { documentTitle } from './documentTitle'
import { documentTypeById } from './registry'

export type PrivateDocumentExport = 'markdown' | 'json'
export const PRIVATE_DOCUMENT_WARNING = 'GM ONLY — contains secrets'

type ExportPortrait = Omit<AssetRef, 'asset_id'>
type ExportField = Exclude<FieldValue, AssetRef | Entry[] | string[]> | ExportPortrait | Array<Entry | string>

/** Neutralize link syntax in structured output as well as in rendered Markdown. */
function literalText(text: string): string {
  return text
    .replace(/\/\/(?=\S)/g, '∕∕')
    .replace(/\bwww\./gi, (prefix) => prefix.slice(0, -1) + '[.]')
    .replaceAll('![', '!［')
    .replace(/\](?=[(:[])/g, '］')
    .replace(/<(?=\/?[a-z]|!|\?)/gi, '‹')
}

function isPortrait(value: Abilities | ExportPortrait): value is ExportPortrait {
  return 'media_type' in value && value.media_type === 'image'
}

function exportField(value: FieldValue): ExportField {
  if (typeof value === 'string') return literalText(value)
  if (Array.isArray(value)) {
    return value.map((item) => typeof item === 'string' ? literalText(item)
      : { name: literalText(item.name), text: literalText(item.text) })
  }
  if (value !== null && typeof value === 'object' && isPortrait(value)) {
    const { media_type, alt, width, height } = value
    return { media_type, alt: literalText(alt), width, height }
  }
  return value
}

function slug(text: string): string {
  return text.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40).replace(/-+$/g, '') || 'document'
}

function markdownLiteral(text: string): string {
  return text.replace(/[\\\x60*_{}[\]()#+\-.!<>|~&]/g, '\\$&')
}

function markdownField(value: ExportField): string {
  if (value === null) return '—'
  if (typeof value === 'string') return value.length ? markdownLiteral(value) : '—'
  if (typeof value === 'number') return String(value)
  if (Array.isArray(value)) {
    if (value.length === 0) return '—'
    return value.map((entry) => typeof entry === 'string'
      ? `- ${markdownLiteral(entry).replaceAll('\n', '\n  ')}`
      : `### ${markdownLiteral(entry.name)}\n\n${markdownLiteral(entry.text)}`).join('\n\n')
  }
  if (isPortrait(value)) return markdownLiteral(value.alt)
  return ABILITY_KEYS.flatMap((key) => typeof value[key] === 'number'
    ? [`- ${ABILITY_LABELS[key]} ${value[key]}`] : []).join('\n') || '—'
}

/** The caller supplies the authorized document returned by the seal endpoint. */
export function buildPrivateDocumentExport(
  document: Document,
  campaignName: string,
  format: PrivateDocumentExport,
  date = new Date(),
) {
  const title = documentTitle(document)
  const type = documentTypeById(document.type)?.label ?? 'Document'
  const version = document.version
  const fields = documentFieldReads(document.type).flatMap(({ key, label }) =>
    Object.hasOwn(document.data, key) ? [{ key, label, value: exportField(document.data[key]) }] : [])
  const bibliography = document.bibliography?.map(({ n, book, chapter, section, page }) => ({
    n, book: literalText(book), chapter: chapter === null ? null : literalText(chapter),
    section: section === null ? null : literalText(section), page,
  }))
  const stamp = [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((part, index) => String(part).padStart(index === 0 ? 4 : 2, '0')).join('')
  const stem = `${slug(campaignName)}-${slug(title)}-gm-${stamp}`
  if (format === 'json') {
    const value = {
      schema_version: document.schema_version,
      type: document.type,
      type_version: document.type_version,
      version: { number: version.number, author: version.author, created_at: version.created_at },
      data: Object.fromEntries(fields.map(({ key, value }) => [key, value])),
      ...(bibliography ? { bibliography } : {}),
    }
    return { filename: `${stem}.json`, mediaType: 'application/json', content: `${JSON.stringify(value, null, 2)}\n` }
  }
  const lines = [PRIVATE_DOCUMENT_WARNING, `# ${markdownLiteral(literalText(title))}`, `${type} · Version ${version.number}`]
  for (const { key, label, value } of fields) {
    if (key !== 'name') lines.push(`## ${label}\n\n${markdownField(value)}`)
  }
  if (bibliography) {
    const references = bibliography.map(({ book, chapter, section, page }) =>
      `- ${[book, chapter, section, page === null ? null : `p. ${page}`].filter(Boolean).map(item => markdownLiteral(String(item))).join(' · ')}`)
    lines.push(`## Bibliography\n\n${references.join('\n')}`)
  }
  return { filename: `${stem}.md`, mediaType: 'text/markdown;charset=utf-8', content: `${lines.join('\n\n')}\n` }
}
