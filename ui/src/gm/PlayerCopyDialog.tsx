import * as React from 'react'
import { createPortal } from 'react-dom'
import { Markdown } from '../components/Markdown'
import { downloadText } from '../downloadText'
import { LibraryDialog } from '../shell/LibraryDialog'
import { CONTRACT_VERSION, type Document, type PlayerDocumentCopyRequest } from './contracts'
import { preparePlayerCopy, type PlayerCopyResult } from './documentApi'
import { defaultRevealFor, documentTypeById } from './registry'
import { revealRows } from './revealFields'
import './PlayerCopyDialog.css'

export interface TableCopySource {
  key: string
  version: number
}

interface PreviewRequest {
  key: string
  version: number
  source: PlayerDocumentCopyRequest['source']
}

interface PlayerCopyDialogProps {
  document: Document
  table: TableCopySource | null
  checkingTable: boolean
  fetchImpl?: typeof fetch
  onClose: () => void
  returnFocus: () => void
  isCurrent: () => boolean
}

export function PlayerCopyDialog({
  document: saved, table, checkingTable, fetchImpl, onClose, returnFocus, isCurrent,
}: PlayerCopyDialogProps): React.JSX.Element {
  const type = documentTypeById(saved.type)
  const fields = React.useMemo(() => type === undefined ? [] : revealRows(type, saved.data)
    .flatMap(({ preview }) => preview.map(({ key, label }) => ({ key, label }))), [type, saved.data])
  const id = React.useId()
  const [source, setSource] = React.useState<'table' | 'current' | null>(
    checkingTable ? null : table === null ? 'current' : 'table',
  )
  const [mask, setMask] = React.useState(() => new Set(type === undefined ? [] : defaultRevealFor(type, type.audience)))
  const [request, setRequest] = React.useState<PreviewRequest | null>(() => table === null ? null : {
    key: table.key, version: table.version, source: { kind: 'table', disclosure_id: table.key },
  })
  const [prepared, setPrepared] = React.useState<{ request: PreviewRequest; result: PlayerCopyResult } | null>(null)
  if (source === null && !checkingTable) {
    setSource(table === null ? 'current' : 'table')
    if (table) setRequest({ key: table.key, version: table.version, source: { kind: 'table', disclosure_id: table.key } })
  }
  const chosen = fields.filter(({ key }) => mask.has(key)).map(({ key }) => key)
  const key = source === 'table' ? table?.key ?? null
    : source === 'current' && chosen.length ? `current:${chosen.join(',')}` : null
  if (request !== null && request.key !== key && source !== null) {
    setRequest(null)
    setPrepared(null)
  }
  const active = request?.key === key ? request : null
  const result = active !== null && prepared?.request === active ? prepared.result : null
  const copy = result?.kind === 'ok' ? result.copy : null
  const busy = active !== null && result === null
  const currentChanged = result?.kind === 'changed' && source === 'current'
  const error = result?.kind === 'changed' ? (source === 'current'
    ? 'The saved version changed. Close this dialog and open it again to preview the latest version.'
    : 'What the table sees changed. Review the options and try again.')
    : result?.kind === 'invalid' ? 'Some selected fields are unavailable. Review the selection and try again.'
      : result?.kind === 'unavailable' ? 'This document is unavailable.'
        : result?.kind === 'failed' ? 'Could not prepare the copy. Try again.' : null

  React.useEffect(() => {
    if (active === null) return
    const abort = new AbortController()
    void preparePlayerCopy(saved.campaign_id, saved.document_id, {
      schema_version: CONTRACT_VERSION, source: active.source,
    }, abort.signal, fetchImpl).then((response) => {
      if (abort.signal.aborted) return
      const checked: PlayerCopyResult = response.kind === 'ok' &&
        (response.copy.type !== saved.type || response.copy.version_number !== active.version)
        ? { kind: 'changed' } : response
      setPrepared({ request: active, result: checked })
    })
    return () => abort.abort()
  }, [active, saved.campaign_id, saved.document_id, saved.type, fetchImpl])

  function choose(which: 'table' | 'current'): void {
    setSource(which)
    setRequest(null)
    setPrepared(null)
  }

  function toggle(field: string): void {
    setMask((previous) => {
      const next = new Set(previous)
      if (next.has(field)) next.delete(field)
      else next.add(field)
      return next
    })
    setRequest(null)
    setPrepared(null)
  }

  function confirm(): void {
    if (key === null || busy || !isCurrent()) return
    if (copy !== null) {
      downloadText(copy.filename, 'text/markdown;charset=utf-8', copy.markdown)
      onClose()
    } else if (source === 'table' && table !== null) {
      setRequest({ key, version: table.version, source: { kind: 'table', disclosure_id: table.key } })
    } else if (source === 'current') {
      setRequest({ key, version: saved.version.number, source: { kind: 'current', expected_version: saved.version.number, mask: chosen } })
    }
  }

  return createPortal(
    <LibraryDialog heading="Player-safe copy" body="Review what the file includes before downloading."
      initialFocus="dialog" returnFocus={returnFocus} allowDismissWhileBusy busy={busy}
      confirmDisabled={key === null || currentChanged}
      confirmLabel={copy !== null ? 'Download Markdown' : busy ? 'Preparing preview…'
        : error && !currentChanged ? 'Try again' : 'Preview copy'}
      cancelLabel="Cancel" error={error} onCancel={onClose} onConfirm={confirm}>
      <fieldset className="player-copy__options">
        <legend>Copy from</legend>
        <label className="player-copy__choice">
          <input type="radio" name={id} checked={source === 'table'} disabled={table === null} onChange={() => choose('table')} />
          What the table sees
        </label>
        <label className="player-copy__choice">
          <input type="radio" name={id} checked={source === 'current'} disabled={checkingTable} onChange={() => choose('current')} />
          Current version
        </label>
        {source === 'table' && table === null && <p role="status">The table copy is unavailable. Choose the current version.</p>}
        {source === null && <p role="status">Checking what the table sees…</p>}
      </fieldset>
      {source === 'current' && (
        <fieldset className="player-copy__options">
          <legend>Include fields</legend>
          {fields.length === 0 && <p>There are no fields available to include.</p>}
          {fields.map(({ key: field, label }) => (
            <label key={field} className="player-copy__choice">
              <input type="checkbox" checked={mask.has(field)} onChange={() => toggle(field)} />
              {label}
            </label>
          ))}
        </fieldset>
      )}
      {copy !== null && (
        <section className="player-copy__preview" aria-label="Copy preview" tabIndex={0}>
          <p className="player-copy__version" role="status">Preview ready · Version {copy.version_number}</p>
          <Markdown source={copy.markdown} />
        </section>
      )}
    </LibraryDialog>,
    window.document.body,
  )
}
