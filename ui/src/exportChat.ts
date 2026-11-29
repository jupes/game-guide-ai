import type { Exchange } from './useChat'
import type { DocumentLink, TimelineItem, ToolResult } from './gm/contracts'
import { pathForScreen } from './shell/routes'
import { fragmentWithKeys } from './shell/workspaceFragment'

export interface WorkbenchChatExport {
  campaignId: string
  conversationId: string
  origin: string
  items: readonly TimelineItem[]
}

function exportedLink(document: DocumentLink, workbench: WorkbenchChatExport) {
  const hash = fragmentWithKeys('', {
    campaignId: workbench.campaignId,
    conversationId: workbench.conversationId,
    documentId: document.document_id,
  })
  return { title: document.title, href: new URL(`${pathForScreen('workspace')}#${hash}`, workbench.origin).href }
}

function exportedToolResult(result: ToolResult | null, workbench: WorkbenchChatExport) {
  if (result === null) return null
  switch (result.result_kind) {
    case 'document':
      return { kind: 'document', document: exportedLink(result.document, workbench) }
    case 'card':
      return { kind: 'card', prose: result.prose, card: result.card, suggestions: result.suggestions }
    case 'media':
      return { kind: 'media', media_type: result.asset.media_type }
  }
}

function exportedEntry(item: TimelineItem, workbench: WorkbenchChatExport) {
  if (item.kind === 'unknown') return { kind: 'unavailable', entry_id: item.entry_id }
  const entry = item.value
  const base = { kind: entry.entry_kind, entry_id: entry.entry_id, created_at: entry.created_at }
  switch (entry.entry_kind) {
    case 'chat':
      return { ...base, mode: entry.mode, prompt: entry.prompt, answer: entry.answer }
    case 'tool':
      return {
        ...base, tool: entry.invocation.tool_id, brief: entry.brief, status: entry.invocation.status,
        error: entry.invocation.error?.code ?? null, result: exportedToolResult(entry.invocation.result, workbench),
      }
    case 'edit': {
      const result = entry.invocation.result
      const scope = entry.scope.kind === 'document' ? { kind: 'document' }
        : { kind: entry.scope.kind, field: entry.scope.field }
      const instruction = entry.instruction.kind === 'text' ? { kind: 'text', text: entry.instruction.text }
        : { kind: 'action', action: entry.instruction.action }
      return {
        ...base, document: exportedLink(entry.document, workbench), scope, instruction,
        status: entry.invocation.status, error: entry.invocation.error?.code ?? null, outcome: result?.outcome ?? null,
        version: result?.outcome === 'changed' ? result.version_number : null,
      }
    }
    case 'session_divider':
      return { ...base, session_id: entry.session_id, boundary: entry.boundary }
    case 'attached_cue':
      return { ...base, cue_id: entry.cue_id }
    case 'attached_image':
      return { ...base, asset_id: entry.asset_id, use: entry.use }
    case 'opaque':
      return { ...base, reason: entry.reason }
  }
}

/** Pure serializer — easy to unit-test without mocking browser APIs. */
export function buildExportPayload(exchanges: readonly Exchange[], workbench?: WorkbenchChatExport) {
  return {
    exported: new Date().toISOString(),
    exchanges: exchanges.map((e) => ({
      prompt: e.prompt,
      status: e.status,
      answer: e.response?.answer ?? null,
      answerable: e.response?.answerable ?? null,
      sources: e.response?.sources ?? [],
      error: e.error ?? null,
    })),
    ...(workbench === undefined ? {} : {
      workbench: { schema_version: 1, entries: workbench.items.map((item) => exportedEntry(item, workbench)) },
    }),
  }
}

/** Triggers a browser file-download with the full conversation as JSON. */
export function exportChat(exchanges: readonly Exchange[], workbench?: WorkbenchChatExport): void {
  const json = JSON.stringify(buildExportPayload(exchanges, workbench), null, 2)
  const blob = new Blob([json], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  const ts = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)
  a.href = url
  a.download = `dnd-chat-${ts}.json`
  a.click()
  URL.revokeObjectURL(url)
}
