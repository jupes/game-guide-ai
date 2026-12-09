import type { ChatMode, ChatResponse, StoredMessage } from './api'

export interface UserMessage {
  id: number
  role: 'user'
  content: string
  status: 'done'
  /** Preserve the original channel when recalling mixed-mode history. */
  mode?: ChatMode
  submittedAt?: number
  /** An edit starts a new branch without overwriting the original prompt. */
  editedFrom?: number
}

export type AssistantMessage = {
  id: number
  role: 'assistant'
  /** Regenerated replies share the same prompt, each with its own id. */
  parentId: number
  content: string
} & (
  | { status: 'pending' | 'streaming' }
  | { status: 'done'; metadata: Omit<ChatResponse, 'answer'> }
  | { status: 'error'; error: string }
)

export type Message = UserMessage | AssistantMessage

/** History is already ordered. Use the same local id allocator as live sends
 * so a delayed recall can never reuse the id of a pending reply. */
export function messagesFromHistory(rows: readonly StoredMessage[], nextId: () => number): Message[] {
  const messages: Message[] = []
  for (const row of rows) {
    if (row.role === 'user') {
      messages.push({ id: nextId(), role: 'user', mode: row.mode, content: row.content, status: 'done' })
      continue
    }
    // Stored rows have no parent pointer. Only the immediately preceding
    // prompt establishes a link. In particular, skip a page-leading orphan.
    const prompt = messages.at(-1)
    if (prompt?.role !== 'user') continue
    messages.push({
      id: nextId(), role: 'assistant', parentId: prompt.id, content: row.content, status: 'done',
      metadata: { sources: [], answerable: true, suggestions: row.suggestions ?? null },
    })
  }
  return messages
}

/** The server can return the turn that just minted the conversation id.
 * Reuse its live messages (including richer metadata) when the stored answer
 * agrees or is still missing. Other live sends, even identical prompts, stay. */
export function mergeRecall(recalled: readonly Message[], live: readonly Message[], adoptedPromptId?: number): Message[] {
  if (adoptedPromptId === undefined) return [...recalled, ...live]
  const prompt = live.find((m) => m.id === adoptedPromptId)
  const reply = live.find((m) => m.role === 'assistant' && m.parentId === adoptedPromptId)
  if (!prompt || !reply) return [...recalled, ...live]
  const index = recalled.findIndex((m) => m.role === 'user' && m.content === prompt.content)
  if (index < 0) return [...recalled, ...live]

  const stored = recalled[index + 1]
  const rest = live.filter((m) => m !== prompt && m !== reply)
  if (stored?.role === 'assistant' && stored.content !== reply.content) return [...recalled, ...rest]
  const after = index + (stored?.role === 'assistant' ? 2 : 1)
  return [...recalled.slice(0, index), prompt, reply, ...recalled.slice(after), ...rest]
}

/** The GM timeline and the existing download format still use paired turns. */
export interface Exchange {
  id: number
  prompt: string
  status: 'pending' | 'done' | 'error'
  response?: ChatResponse
  error?: string
  submittedAt?: number
}

export function toExchanges(messages: readonly Message[]): Exchange[] {
  const replies = new Map<number, AssistantMessage[]>()
  for (const message of messages) {
    if (message.role !== 'assistant') continue
    const siblings = replies.get(message.parentId)
    if (siblings) siblings.push(message)
    else replies.set(message.parentId, [message])
  }

  const turns: Exchange[] = []
  for (const message of messages) {
    if (message.role !== 'user') continue
    const prompt = { prompt: message.content, submittedAt: message.submittedAt }
    const answers = replies.get(message.id)
    if (!answers) turns.push({ ...prompt, id: message.id, status: 'done' })
    for (const reply of answers ?? []) {
      const turn = { ...prompt, id: reply.id }
      if (reply.status === 'done') {
        turns.push({ ...turn, status: 'done', response: { ...reply.metadata, answer: reply.content } })
      } else if (reply.status === 'error') {
        turns.push({ ...turn, status: 'error', error: reply.error })
      } else {
        turns.push({ ...turn, status: 'pending' })
      }
    }
  }
  return turns
}
