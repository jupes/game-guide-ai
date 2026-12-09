import { describe, expect, it } from 'vitest'
import { mergeRecall, toExchanges, type Message } from './chatMessages'
import { buildExportPayload } from './exportChat'

const prompt = { id: 1, role: 'user', content: 'Which road?', status: 'done', submittedAt: 42 } as const
const reply = {
  id: 2, role: 'assistant', parentId: prompt.id, status: 'done', content: 'North.',
  metadata: { sources: [], answerable: true },
} satisfies Message

describe('adopted conversation history', () => {
  const storedPrompt = { ...prompt, id: 3 }
  const storedReply = { ...reply, id: 4, parentId: storedPrompt.id }

  it('keeps the live answer when only its prompt has been stored', () => {
    const next = { ...prompt, id: 5, content: 'How far?' }
    expect(mergeRecall([storedPrompt, next], [prompt, reply], prompt.id)).toEqual([prompt, reply, next])
  })

  it('uses a differing stored answer once and keeps the stored parent link', () => {
    const history = [storedPrompt, { ...storedReply, content: 'South.' }]
    expect(mergeRecall(history, [prompt, reply], prompt.id)).toEqual(history)
  })

  it('does not collapse an ordinary repeated question into history', () => {
    const history = [storedPrompt, storedReply]
    expect(mergeRecall(history, [prompt, reply])).toEqual([...history, prompt, reply])
  })
})

describe('paired timeline and export formats', () => {
  it('preserves separate outcomes for regenerated replies and an edited, partially answered prompt', () => {
    const messages: Message[] = [
      prompt, reply,
      { id: 3, role: 'user', editedFrom: prompt.id, content: 'Which river?', status: 'done' },
      { id: 4, role: 'assistant', parentId: prompt.id, content: '', status: 'error', error: 'Unavailable' },
      { id: 5, role: 'assistant', parentId: 3, content: 'The river', status: 'streaming' },
      { id: 6, role: 'user', content: 'Unanswered', status: 'done' },
    ]
    const turns = toExchanges(messages)
    expect(turns[0].submittedAt).toBe(42)
    expect(new Set(turns.map((turn) => turn.id)).size).toBe(4)
    expect(buildExportPayload(turns).exchanges).toMatchObject([
      { prompt: 'Which road?', status: 'done', answer: 'North.', answerable: true, error: null },
      { prompt: 'Which road?', status: 'error', answer: null, error: 'Unavailable' },
      { prompt: 'Which river?', status: 'pending', answer: null, error: null },
      { prompt: 'Unanswered', status: 'done', answer: null, error: null },
    ])
  })
})
