import { useRef, useState } from 'react'
import { Button } from '../ds/Button'
import { useCanvasActions, useCanvasState } from '../shell/canvasContext'
import { attachRulesBibliography } from './documentApi'

const COPIES = {
  conflict: 'The Lore document changed. Reopen it to review the latest version before trying again.',
  failed: 'Couldn’t attach citations. Try again.',
  invalid: 'This card’s citations could not be attached.',
  limit: 'The account’s document storage is full.',
  throttled: 'Please wait a moment before trying again.',
  unauthorized: 'Sign in again to attach citations.',
  unavailable: 'The Lore document or Rules card is unavailable.',
  unsupported: 'This card’s citations or the Lore version could not be used.',
}

export function RulesBibliographyAction({ campaignId, conversationId, entryId, announce }: {
  campaignId: string
  conversationId: string
  entryId: string
  announce: (message: string) => void
}) {
  const { doc } = useCanvasState()
  const { acceptDocument, flushBeforeLeaving, readOpenDocument } = useCanvasActions()
  const target = doc.kind === 'open' && doc.document.campaign_id === campaignId
    && doc.document.type === 'lore' && !doc.document.archived ? doc.document : null
  const targetId = target?.document_id ?? null
  const [notice, setNotice] = useState<{ targetId: string | null; message: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const sending = useRef(false)

  function report(message: string) {
    setNotice({ targetId, message })
    announce(message)
  }

  async function attach(trigger: HTMLButtonElement) {
    if (sending.current) return
    if (!target) {
      report('Open a Lore document in Canvas to attach citations.')
      return
    }
    sending.current = true
    setBusy(true)
    setNotice(null)
    try {
      if (!(await flushBeforeLeaving()) || !trigger.isConnected) return
      const saved = readOpenDocument()
      if (!saved || saved.document_id !== target.document_id || saved.archived) return
      if (JSON.stringify(saved.bibliography ?? null) !== JSON.stringify(target.bibliography ?? null)) {
        report('The Lore document’s citations changed. Review them before replacing them.')
        return
      }
      const result = await attachRulesBibliography(saved, conversationId, entryId)
      if (!trigger.isConnected || readOpenDocument()?.document_id !== saved.document_id) return
      if (result.kind === 'ok') {
        acceptDocument(result.document)
        report('Citations attached to Lore.')
      } else {
        report(COPIES[result.kind])
      }
    } finally {
      sending.current = false
      if (trigger.isConnected) setBusy(false)
    }
  }

  return <div className="assistant-lane__actions assistant-lane__bibliography">
    <Button variant="text" size="small" aria-disabled={busy || undefined}
      onClick={event => void attach(event.currentTarget)}>
      {busy ? 'Attaching…' : target?.bibliography ? 'Replace citations' : 'Attach citations'}
    </Button>
    {target && <span>To {String(target.data.name)}</span>}
    {notice?.targetId === targetId && <span>{notice.message}</span>}
  </div>
}
