import * as React from 'react'
import { createPortal } from 'react-dom'
import { Markdown } from '../components/Markdown'
import { downloadText } from '../downloadText'
import { recordDocumentExport } from '../metrics/metrics'
import { LibraryDialog } from '../shell/LibraryDialog'
import { CONTRACT_VERSION, type Document, type PlayerDocumentCopyRequest } from './contracts'
import { preparePlayerCopy, type PlayerCopyResult } from './documentApi'
import { buildPrivateDocumentExport } from './documentExport'
import { printDocumentCopy } from './printDocumentCopy'
import { defaultRevealFor, documentTypeById } from './registry'
import { revealRows } from './revealFields'
import './DocumentCopyDialog.css'

export interface TableCopySource {
  key: string
  version: number
}

interface PreviewRequest {
  key: string
  version: number
  source: PlayerDocumentCopyRequest['source']
}

export type DocumentCopyAction = { kind: 'download' } | { kind: 'print'; campaignName: string }

interface DocumentCopyDialogProps {
  document: Document
  table: TableCopySource | null
  checkingTable: boolean
  action: DocumentCopyAction
  fetchImpl?: typeof fetch
  onClose: () => void
  returnFocus: () => void
  isCurrent: () => boolean
}

export function DocumentCopyDialog({
  document: saved, table, checkingTable, action, fetchImpl, onClose, returnFocus, isCurrent,
}: DocumentCopyDialogProps): React.JSX.Element {
  const type = documentTypeById(saved.type)
  const fields = React.useMemo(() => type === undefined ? [] : revealRows(type, saved.data)
    .flatMap(({ preview }) => preview.map(({ key, label }) => ({ key, label }))), [type, saved.data])
  const id = React.useId()
  const previewRef = React.useRef<HTMLElement>(null)
  const [variant, setVariant] = React.useState<'players' | 'gm'>('players')
  const [printFailed, setPrintFailed] = React.useState(false)
  const [source, setSource] = React.useState<'table' | 'current' | null>(
    checkingTable ? null : table === null ? 'current' : 'table',
  )
  const [mask, setMask] = React.useState(() => new Set(type === undefined ? [] : defaultRevealFor(type, type.audience)))
  const [request, setRequest] = React.useState<PreviewRequest | null>(() => table === null ? null : {
    key: table.key, version: table.version, source: { kind: 'table', disclosure_id: table.key },
  })
  const [prepared, setPrepared] = React.useState<{ request: PreviewRequest; result: PlayerCopyResult } | null>(null)
  if (source === null && !checkingTable && variant === 'players') {
    setSource(table === null ? 'current' : 'table')
    if (table) setRequest({ key: table.key, version: table.version, source: { kind: 'table', disclosure_id: table.key } })
  }
  const chosen = fields.filter(({ key }) => mask.has(key)).map(({ key }) => key)
  const key = variant === 'gm' ? null : source === 'table' ? table?.key ?? null
    : source === 'current' && chosen.length ? `current:${chosen.join(',')}` : null
  if (request !== null && request.key !== key && source !== null) {
    setRequest(null)
    setPrepared(null)
    setPrintFailed(false)
  }
  const active = request?.key === key ? request : null
  const result = active !== null && prepared?.request === active ? prepared.result : null
  const copy = result?.kind === 'ok' ? result.copy : null
  const gmMarkdown = React.useMemo(() => action.kind === 'print' && variant === 'gm'
    ? buildPrivateDocumentExport(saved, action.campaignName, 'markdown').content : null, [action, saved, variant])
  const previewMarkdown = gmMarkdown ?? copy?.markdown ?? null
  const busy = active !== null && result === null
  const currentChanged = result?.kind === 'changed' && source === 'current'
  const error = printFailed ? 'The print view could not open. Allow pop-ups for this site and try again.'
    : result?.kind === 'changed' ? (source === 'current'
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
    setPrintFailed(false)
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
    setPrintFailed(false)
  }

  function chooseVariant(next: 'players' | 'gm'): void {
    setVariant(next)
    setRequest(null)
    setPrepared(null)
    setPrintFailed(false)
  }

  function confirm(): void {
    if (busy || !isCurrent()) return
    if (action.kind === 'print' && previewMarkdown !== null) {
      const markup = previewRef.current?.querySelector<HTMLElement>('.aether-markdown')
      if (markup && printDocumentCopy(markup, variant === 'gm')) {
        recordDocumentExport(variant === 'gm' ? 'gm_print' : 'player_print', saved.type)
        onClose()
      } else {
        setPrintFailed(true)
      }
      return
    }
    if (key === null) return
    if (copy !== null) {
      downloadText(copy.filename, 'text/markdown;charset=utf-8', copy.markdown)
      recordDocumentExport('player_markdown', copy.type)
      onClose()
    } else if (source === 'table' && table !== null) {
      setRequest({ key, version: table.version, source: { kind: 'table', disclosure_id: table.key } })
    } else if (source === 'current') {
      setRequest({ key, version: saved.version.number, source: { kind: 'current', expected_version: saved.version.number, mask: chosen } })
    }
  }

  return createPortal(
    <LibraryDialog heading={action.kind === 'print' ? 'Print document' : 'Player-safe copy'}
      body={action.kind === 'print' ? 'Review the copy before printing.' : 'Review what the file includes before downloading.'}
      initialFocus="dialog" returnFocus={returnFocus} allowDismissWhileBusy showTableStop busy={busy}
      confirmDisabled={(key === null && gmMarkdown === null) || currentChanged}
      confirmLabel={printFailed ? 'Try again' : previewMarkdown !== null
        ? action.kind === 'print' ? 'Print' : 'Download Markdown' : busy ? 'Preparing preview…'
        : error && !currentChanged ? 'Try again' : 'Preview copy'}
      cancelLabel="Cancel" error={error} onCancel={onClose} onConfirm={confirm}>
      {action.kind === 'print' && (
        <fieldset className="player-copy__options">
          <legend>Print copy</legend>
          <label className="player-copy__choice">
            <input type="radio" name={`${id}-variant`} checked={variant === 'players'} onChange={() => chooseVariant('players')} />
            Player-safe copy
          </label>
          <label className="player-copy__choice">
            <input type="radio" name={`${id}-variant`} checked={variant === 'gm'} onChange={() => chooseVariant('gm')} />
            GM copy
          </label>
        </fieldset>
      )}
      {variant === 'players' && <fieldset className="player-copy__options">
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
      </fieldset>}
      {variant === 'players' && source === 'current' && (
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
      {previewMarkdown !== null && (
        <section className="player-copy__preview" aria-label="Copy preview" tabIndex={0} ref={previewRef}>
          <p className="player-copy__version" role="status">Preview ready · Version {copy?.version_number ?? saved.version.number}</p>
          <Markdown source={previewMarkdown} />
        </section>
      )}
    </LibraryDialog>,
    window.document.body,
  )
}
