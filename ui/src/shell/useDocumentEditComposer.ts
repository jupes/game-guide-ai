import * as React from 'react'
import { CONTRACT_VERSION, type EditInvocation, type EditRequest } from '../gm/contracts'
import { getDocument, submitAssistantEdit } from '../gm/documentApi'
import { assistantCanEdit, documentFieldReads } from '../gm/documentFields'
import { documentTitle } from '../gm/documentTitle'
import type { DraftStore } from '../gm/drafts'
import { documentTypeById } from '../gm/registry'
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

export function useDocumentEditComposer({ active, conversationId, drafts, focus, notice }: EditorOptions) {
  const { scope, isCurrentScope } = useCampaign()
  const { mode, conversationId: selectedId, setConversationId } = useAppNav()
  const { ensureThread } = useCampaignThreads()
  const { assistantTargets, assistantRuns } = useAssistantCanvas()
  const {
    readOpenDocument, registerAssistantArm, readAssistantTarget, setAssistantTarget, setView, flushBeforeLeaving,
    setAssistantRun, finishAssistantRun, setAssistantChange, acceptDocument, bumpDocumentsVersion,
  } = useCanvasActions()
  const target = active ? assistantTargets.get(conversationId) : undefined
  const documentBusy = target !== undefined && [...assistantRuns.values()].some(({ invocation }) =>
    invocation.document_id === target.documentId && invocation.status === 'working')
  const [preparing, setPreparing] = React.useState(false)
  const [issue, setIssue] = React.useState<{ thread: string | null; draft: string; message: string } | null>(null)
  const preparingRef = React.useRef(false)
  const session = React.useRef<{ conversationId: string | null; draft: string } | null>(null)

  React.useLayoutEffect(() => {
    session.current = active && mode === 'gm' ? { conversationId, draft: drafts.draft } : null
    return () => { session.current = null }
  }, [active, mode, conversationId, drafts.draft])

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

  async function send(request: EditRequest, working: EditInvocation, originalDraft: string): Promise<void> {
    const response = await submitAssistantEdit(request)
    if (scope === null || !isCurrentScope(scope.key)) return
    if (response.kind === 'ok') {
      await acceptInvocation(response.invocation)
      return
    }
    if (response.kind === 'lost') {
      finishAssistantRun(request.invocation_id, working, 'lost')
      return
    }
    setAssistantRun(request.invocation_id)
    if (response.kind === 'unauthorized') return
    drafts.restoreDraft(originalDraft, request.conversation_id)
    if (session.current?.conversationId === request.conversation_id) {
      const message = response.kind === 'refused' ? response.message : 'This document is unavailable.'
      setIssue({ thread: request.conversation_id, draft: originalDraft, message })
      notice(message)
    }
  }

  async function submit(instruction: string): Promise<void> {
    if (scope === null || target === undefined || documentBusy || preparingRef.current) return
    const originalDraft = drafts.draft
    preparingRef.current = true
    setPreparing(true)
    try {
      if (!(await flushBeforeLeaving()) || !isCurrentScope(scope.key) ||
          session.current?.conversationId !== conversationId || readAssistantTarget(conversationId) !== target) return
      const thread = conversationId ?? await ensureThread()
      if (!isCurrentScope(scope.key) || session.current?.conversationId !== conversationId ||
          readAssistantTarget(conversationId) !== target) return
      if (thread === null) {
        const message = 'The conversation could not start. Try again.'
        setIssue({ thread: conversationId, draft: originalDraft, message })
        notice(message)
        return
      }
      const document = readOpenDocument()
      if (document?.document_id !== target.documentId || document.archived) return
      const type = documentTypeById(document.type)
      if (!type) return
      const id = crypto.randomUUID()
      const now = new Date().toISOString()
      const working: EditInvocation = {
        schema_version: CONTRACT_VERSION, invocation_id: id, document_id: document.document_id,
        status: 'working', attempt: 1, cancel_requested: false, created_at: now, updated_at: now, result: null, error: null,
      }
      const editScope: Extract<EditRequest['scope'], { kind: 'document' | 'field' }> = target.field
        ? { kind: 'field', field: target.field.key }
        : { kind: 'document' }
      const request: EditRequest = {
        schema_version: CONTRACT_VERSION, invocation_id: id, campaign_id: document.campaign_id,
        conversation_id: thread, document_id: document.document_id, base_write_revision: document.write_revision,
        scope: editScope, instruction: { kind: 'text', text: instruction },
      }
      setAssistantTarget(conversationId)
      setIssue(null)
      setAssistantChange(null)
      if (session.current.draft === originalDraft) drafts.setDraft('')
      else if (conversationId === null) drafts.moveToThread(thread)
      setAssistantRun(id, {
        conversationId: thread, instruction, invocation: working, scope: editScope, transport: 'sending',
        link: { document_id: document.document_id, title: documentTitle(document), type: type.id, library_category: type.library_category },
      })
      if (conversationId === null && selectedId === null) setConversationId(thread)
      void send(request, working, originalDraft)
    } finally {
      preparingRef.current = false
      setPreparing(false)
    }
  }

  return {
    runs: assistantRuns,
    editTarget: target && {
      title: target.title, field: target.field?.label, preparing, documentBusy,
      onSubmit: (text: string) => void submit(text), onClear: clear,
    },
    editIssue: issue?.thread === conversationId && issue.draft === drafts.draft ? issue.message : undefined,
    clear,
    onEditStatus: (invocation: EditInvocation) => {
      if (assistantRuns.has(invocation.invocation_id)) void acceptInvocation(invocation)
    },
  }
}
