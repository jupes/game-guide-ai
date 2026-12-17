import type { AssistantMessage, Message, UserMessage } from './chatMessages'

/** A position in the conversation can have edited prompts, each with its
 * own answers. Store only IDs here. The transcript owns all message content. */
interface Versions<T> {
  items: readonly T[]
  index: number
}
type Prompts = Versions<Versions<string>>
export type VariantKind = 'prompt' | 'answer'

export interface Branches {
  choices: ReadonlyMap<string, Prompts>
  /** A follow-up belongs to the answer that was visible when it was sent. */
  after: ReadonlyMap<string, string>
}

export const noBranches: Branches = { choices: new Map(), after: new Map() }

function initial<T>(item: T): Versions<T> {
  return { items: [item], index: 0 }
}

function append<T>(versions: Versions<T>, item: T): Versions<T> {
  return { items: [...versions.items, item], index: versions.items.length }
}

function change(
  state: Branches, slot: string, kind: VariantKind,
  update: (prompts: Prompts) => Prompts,
  updateAnswers: (answers: Versions<string>) => Versions<string>,
): Branches {
  const prompts = state.choices.get(slot) ?? initial(initial(slot))
  const next = kind === 'prompt' ? update(prompts) : {
    ...prompts,
    items: prompts.items.map((answers, i) => i === prompts.index ? updateAnswers(answers) : answers),
  }
  return { ...state, choices: new Map(state.choices).set(slot, next) }
}

export function fork(state: Branches, slot: string, kind: VariantKind, key: string): Branches {
  return change(state, slot, kind, prompts => append(prompts, initial(key)), answers => append(answers, key))
}

export function selectVersion(state: Branches, slot: string, kind: VariantKind, index: number): Branches {
  const select = <T>(versions: Versions<T>) =>
    versions.items[index] === undefined ? versions : { ...versions, index }
  return change(state, slot, kind, select, select)
}

export interface VisibleTurn {
  key: string
  prompt: Versions<Versions<string>>
  answer: Versions<string>
}

/** Walk chat positions in transcript order. A regenerated reply occupies its
 * original slot. Only that reply's descendants follow it. GM tools, edits,
 * attachments and session boundaries are independent of the chat path. */
export function visibleTurns(keys: readonly string[], state: Branches): Map<string, VisibleTurn> {
  const alternatives = new Set<string>()
  for (const [slot, prompts] of state.choices) {
    for (const answers of prompts.items) {
      for (const key of answers.items) if (key !== slot) alternatives.add(key)
    }
  }
  const visible = new Map<string, VisibleTurn>()
  const selected = new Set<string>()
  let previous: string | undefined
  for (const slot of keys) {
    if (alternatives.has(slot)) continue
    const parent = state.after.get(slot) ?? previous
    previous = slot
    if (parent !== undefined && !selected.has(parent)) continue
    const prompt = state.choices.get(slot) ?? initial(initial(slot))
    const answer = prompt.items[prompt.index]
    const key = answer.items[answer.index]
    selected.add(key)
    visible.set(slot, { key, prompt, answer })
  }
  return visible
}

export interface MessageTurn {
  prompt: UserMessage
  reply?: AssistantMessage
}

/** Index the flat list by reply ID for navigation without duplicating the
 * prompt in state. A trailing unanswered prompt also has a place in the UI. */
export function messageTurns(messages: readonly Message[]): Map<string, MessageTurn> {
  const turns = new Map<string, MessageTurn>()
  const prompts = new Map<number, UserMessage>()
  for (const message of messages) {
    if (message.role === 'user') {
      prompts.set(message.id, message)
      turns.set(`live:${message.id}`, { prompt: message })
    } else {
      const prompt = prompts.get(message.parentId)
      if (!prompt) continue
      turns.delete(`live:${prompt.id}`)
      turns.set(`live:${message.id}`, { prompt, reply: message })
    }
  }
  return turns
}
