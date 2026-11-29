import * as React from 'react'
import { CONTRACT_VERSION, type EditInstruction, type EditInvocation, type EditRequest } from '../gm/contracts'
import { getDocument, retryAssistantEdit, submitAssistantEdit } from '../gm/documentApi'
import { assistantCanEdit, documentFieldReads } from '../gm/documentFields'
import { documentTitle } from '../gm/documentTitle'
import type { DraftStore } from '../gm/drafts'
import type { GmTurn } from '../gm/gmTimeline'
import { documentTypeById } from '../gm/registry'
import type { DocumentSelection, EditAction } from '../gm/SelectionBar'
import { parseDraft } from '../gm/slash'
import { useAppNav } from './AppNav'
import { useCampaign } from './campaignContext'
import { useCampaignThreads } from './campaignThreads'
import { useAssistantCanvas, useCanvasActions } from './canvasContext'

interface EditorOptions {
  active: boolean
  conversationId: string | null
  drafts: DraftStore
  focus: () => void
  notice: (message: string) => void
}

interface SelectedProse {
  documentId: string
  span: DocumentSelection
}

export function useDocumentEditComposer({ active, conversationId, drafts, focus, notice }: EditorOptions) {
  const { scope, isCurrentScope } = useCampaign()
  const { mode, conversationId: selectedId, setConversationId } = useAppNav()
  const { ensureThread } = useCampaignThreads()
  const { assistantTargets, assistantRuns, assistantEditableDocumentId } = useAssistantCanvas()
  const {
    readOpenDocument, registerAssistantArm, requestAssistantArm, registerAssistantSelection, readAssistantTarget,
    setAssistantTarget, setView, flushBeforeLeaving,
    setAssistantRun, finishAssistantRun, setAssistantChange, acceptDocument, bumpDocumentsVersion,
  } = useCanvasActions()
  const target = active ? assistantTargets.get(conversationId) : undefined
  const documentBusy = target !== undefined && [...assistantRuns.values()].some(({ invocation }) =>
    invocation.document_id === target.documentId && invocation.status === 'working')
  const [preparing, setPreparing] = React.useState(false)
  const [issue, setIssue] = React.useState<{ thread: string | null; draft: string; message: string } | null>(null)
  const preparingRef = React.useRef(false)
  const visit = React.useMemo(() => ({ active, mode, conversationId, scopeKey: scope?.key }),
    [active, mode, conversationId, scope?.key])
  const session = React.useRef<{ conversationId: string | null; draft: string; visit: typeof visit } | null>(null)
  const startSelection = React.useRef<(id: string, action: EditAction, span: DocumentSelection) => Promise<string | null>>(
    () => Promise.resolve(null),
  )

  React.useLayoutEffect(() => {
    session.current = active && mode === 'gm' ? { conversationId, draft: drafts.draft, visit } : null
    return () => { session.current = null }
  }, [active, mode, conversationId, drafts.draft, visit])

  React.useLayoutEffect(() => {
    if (!active || mode !== 'gm') return
    return registerAssistantArm((document, key) => {
      const field = key === undefined ? undefined : documentFieldReads(document.type)
        .find((candidate) => candidate.key === key && assistantCanEdit(candidate))
      if (key !== undefined && field === undefined) return
      // Return the narrow layout to the composer for either the target or the
      // explanation, so the keyboard and the error are in the same view.
      setView('chat')
      focus()
      const parsed = parseDraft(drafts.draft)
      if (parsed.kind !== 'plain' && parsed.kind !== 'escaped') {
        const message = 'Clear the /command first'
        setIssue({ thread: conversationId, draft: drafts.draft, message })
        notice(message)
        return
      }
      const title = documentTitle(document)
      setIssue(null)
      setAssistantTarget(conversationId, {
        documentId: document.document_id, title, field: field && { key: field.key, label: field.label },
      })
      notice(`Editing ${title} · ${field?.label ?? 'whole document'}`)
    })
  }, [active, mode, registerAssistantArm, drafts.draft, conversationId, focus, notice, setAssistantTarget, setView])

  React.useLayoutEffect(() => {
    startSelection.current = (documentId, action, span) => submit({ kind: 'action', action }, { documentId, span })
  })
  React.useLayoutEffect(() => {
    if (!active || mode !== 'gm') return
    return registerAssistantSelection((document, action, span) => startSelection.current(document.document_id, action, span))
  }, [active, mode, registerAssistantSelection])

  function clear(): void {
    if (!readAssistantTarget(conversationId)) return
    setAssistantTarget(conversationId)
    notice('Document edit target cleared.')
  }

  async function acceptInvocation(invocation: EditInvocation): Promise<void> {
    if (!finishAssistantRun(invocation.invocation_id, invocation)) return
    if (invocation.result?.outcome !== 'changed' || scope === null || !isCurrentScope(scope.key)) return
    const { document_id: id, result } = invocation
    if (readOpenDocument()?.document_id !== id) {
      bumpDocumentsVersion()
      return
    }
    const read = await getDocument(scope.campaignId, id)
    if (!isCurrentScope(scope.key) || readOpenDocument()?.document_id !== id ||
        read.kind !== 'ok' || read.document.write_revision < result.write_revision) return
    acceptDocument(read.document)
    if (read.document.write_revision === result.write_revision) {
      setAssistantChange({ documentId: id, revision: result.write_revision, fields: result.changed_fields })
    }
  }

  async function send(request: EditRequest, working: EditInvocation, originalDraft?: string): Promise<string | null> {
    const response = await submitAssistantEdit(request)
    if (scope === null || !isCurrentScope(scope.key)) return null
    if (response.kind === 'ok') {
      await acceptInvocation(response.invocation)
      return null
    }
    if (response.kind === 'lost') {
      finishAssistantRun(request.invocation_id, working, 'lost')
      return null
    }
    setAssistantRun(request.invocation_id)
    if (response.kind === 'unauthorized') return null
    const message = response.kind === 'refused' ? response.message : 'This document is unavailable.'
    if (originalDraft === undefined) return message
    drafts.restoreDraft(originalDraft, request.conversation_id)
    if (session.current?.conversationId === request.conversation_id) {
      setIssue({ thread: request.conversation_id, draft: originalDraft, message })
      notice(message)
    }
    return null
  }

  async function retry(turn: Extract<GmTurn, { kind: 'edit' }>): Promise<string | null> {
    if (scope === null || conversationId === null || session.current?.visit !== visit) return null
    const { invocation, document, instruction, scope: editScope } = turn
    const id = invocation.invocation_id
    const previous = assistantRuns.get(id)
    if (preparingRef.current || [...assistantRuns.values()].some(({ invocation: held }) =>
      held.document_id === invocation.document_id && held.status === 'working')) {
      return 'Wait for the current assistant edit to finish.'
    }
    const stillCurrent = () => isCurrentScope(scope.key) && session.current?.visit === visit
    preparingRef.current = true
    try {
      if (readOpenDocument()?.document_id === invocation.document_id && !(await flushBeforeLeaving())) return null
      if (!stillCurrent()) return null
      const working: EditInvocation = {
        ...invocation, attempt: invocation.attempt + 1, status: 'working', cancel_requested: false, result: null, error: null,
      }
      setAssistantRun(id, { conversationId, link: document, instruction, invocation: working, scope: editScope, transport: 'sending' })
      if (readOpenDocument()?.document_id === invocation.document_id) setAssistantChange(null)
      const response = await retryAssistantEdit(scope.campaignId, conversationId, invocation)
      if (!isCurrentScope(scope.key)) return null
      if (response.kind === 'ok') {
        await acceptInvocation(response.invocation)
        return null
      }
      if (response.kind === 'lost') {
        finishAssistantRun(id, working, 'lost')
        return null
      }
      setAssistantRun(id, previous)
      return response.kind === 'refused' ? response.message
        : response.kind === 'unavailable' ? 'This edit is unavailable.' : null
    } finally {
      preparingRef.current = false
    }
  }

  async function submit(instruction: EditInstruction, selected?: SelectedProse): Promise<string | null> {
    const documentId = selected?.documentId ?? target?.documentId
    if (scope === null || documentId === undefined || preparingRef.current) return null
    if ([...assistantRuns.values()].some(({ invocation }) =>
      invocation.document_id === documentId && invocation.status === 'working')) return null
    const scopeKey = scope.key
    const stillCurrent = () => isCurrentScope(scopeKey) && session.current?.conversationId === conversationId &&
      (selected !== undefined || readAssistantTarget(conversationId) === target)
    const originalDraft = selected ? undefined : drafts.draft
    preparingRef.current = true
    setPreparing(true)
    try {
      if (!(await flushBeforeLeaving()) || !stillCurrent() || readOpenDocument()?.document_id !== documentId) return null
      const thread = conversationId ?? await ensureThread()
      if (!stillCurrent()) return null
      if (thread === null) {
        const message = 'The conversation could not start. Try again.'
        if (originalDraft === undefined) return message
        setIssue({ thread: conversationId, draft: originalDraft, message })
        notice(message)
        return null
      }
      const document = readOpenDocument()
      if (document?.document_id !== documentId || document.archived) return null
      const type = documentTypeById(document.type)
      if (!type) return null
      if (selected) {
        const { field, start, end, text } = selected.span
        const declaration = documentFieldReads(document.type).find((candidate) => candidate.key === field)
        const saved = Object.hasOwn(document.data, field) ? document.data[field] : undefined
        if (declaration?.kind !== 'prose' || !assistantCanEdit(declaration) || typeof saved !== 'string' ||
            [...saved].slice(start, end).join('') !== text) return 'The selection changed. Select the text again.'
      }
      const id = crypto.randomUUID()
      const now = new Date().toISOString()
      const working: EditInvocation = {
        schema_version: CONTRACT_VERSION, invocation_id: id, document_id: document.document_id,
        status: 'working', attempt: 1, cancel_requested: false, created_at: now, updated_at: now, result: null, error: null,
      }
      const editScope: EditRequest['scope'] = selected
        ? { kind: 'selection', field: selected.span.field, start: selected.span.start, end: selected.span.end, text: selected.span.text }
        : target?.field ? { kind: 'field', field: target.field.key } : { kind: 'document' }
      const request: EditRequest = {
        schema_version: CONTRACT_VERSION, invocation_id: id, campaign_id: document.campaign_id,
        conversation_id: thread, document_id: document.document_id, base_write_revision: document.write_revision,
        scope: editScope, instruction,
      }
      setAssistantTarget(conversationId)
      setIssue(null)
      setAssistantChange(null)
      if (originalDraft !== undefined && session.current?.draft === originalDraft) drafts.setDraft('')
      else if (conversationId === null) drafts.moveToThread(thread)
      setAssistantRun(id, {
        conversationId: thread, instruction, invocation: working, transport: 'sending',
        scope: editScope.kind === 'selection' ? { kind: 'selection', field: editScope.field } : editScope,
        link: { document_id: document.document_id, title: documentTitle(document), type: type.id, library_category: type.library_category },
      })
      if (conversationId === null && selectedId === null) setConversationId(thread)
      return send(request, working, originalDraft)
    } finally {
      preparingRef.current = false
      setPreparing(false)
    }
  }

  return {
    runs: assistantRuns,
    editAgain: active && mode === 'gm' && assistantEditableDocumentId !== null ? {
      documentId: assistantEditableDocumentId,
      onPress: () => requestAssistantArm(undefined, assistantEditableDocumentId),
    } : undefined,
    retryEdit: active && scope !== null && conversationId !== null ? retry : undefined,
    editTarget: target && {
      title: target.title, field: target.field?.label, preparing, documentBusy,
      onSubmit: (text: string) => void submit({ kind: 'text', text }), onClear: clear,
    },
    editIssue: issue?.thread === conversationId && issue.draft === drafts.draft ? issue.message : undefined,
    clear,
    onEditStatus: (invocation: EditInvocation) => {
      if (assistantRuns.has(invocation.invocation_id)) void acceptInvocation(invocation)
    },
  }
}
