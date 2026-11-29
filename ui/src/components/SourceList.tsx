import type { Source } from '../api'
import './SourceList.css'

type ListedSource = Pick<Source, 'book' | 'chapter' | 'section' | 'page'> & Partial<Pick<Source, 'entity' | 'snippet'>>

/** Collapsible citations — collapsed by default with a count badge. */
export function SourceList({ sources, numbers }: { sources: readonly ListedSource[]; numbers?: readonly number[] }) {
  if (sources.length === 0) return null
  return (
    <details className="sources">
      <summary className="aether-focus-ring">
        {sources.length} source{sources.length === 1 ? '' : 's'}
      </summary>
      <ul>
        {sources.map((s, i) => (
          <li key={i}>
            <span className="source-ref">
              [{numbers?.[i] ?? i + 1}] <strong>{s.entity ?? s.section ?? s.chapter ?? s.book}</strong>
              {' — '}
              <span className="source-book">{s.book}</span>
              {s.page != null && <span className="source-page">, p.{s.page}</span>}
            </span>
            {s.snippet !== undefined && <blockquote className="source-snippet">{s.snippet}</blockquote>}
          </li>
        ))}
      </ul>
    </details>
  )
}
