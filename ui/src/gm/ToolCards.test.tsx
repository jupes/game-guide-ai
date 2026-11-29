import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ToolCardBody } from './ToolCards'
import { TOOL_CARD_FIXTURES } from './laneFixtures'
import type { CardContent } from './contracts'
import { toolById } from './registry'

describe('compact Workbench card renderers', () => {
  it.each([
    ['loot', 'The offering box', 'UL', 2],
    ['names', 'Names for the coast', 'UL', 2],
    ['hooks', 'Riverside hooks', 'OL', 1],
  ] as const)('renders %s with a compact card, registry metadata, and a real list', (kind, title, tag, count) => {
    const { container } = render(<ToolCardBody card={TOOL_CARD_FIXTURES[kind]} />)
    const meta = toolById(kind)!
    const group = screen.getByRole('group', { name: meta.label })
    expect(within(group).getByRole('heading', { name: title, level: 3 })).toBeInTheDocument()
    expect(within(group).getByRole('list').tagName).toBe(tag)
    expect(within(group).getAllByRole('listitem')).toHaveLength(count)
    expect(container.querySelector('.game-content-card--compact')).toBeInTheDocument()
    const icon = container.querySelector('.game-content-card__kicker-icon')
    expect(icon).toHaveTextContent(meta.icon)
    expect(icon).toHaveAttribute('aria-hidden', 'true')
    expect(within(group).getByRole('button', { name: `Copy ${kind} card` })).toBeVisible()
    expect(within(group).queryByRole('link')).toBeNull()
  })

  it('renders loot quantity, value, and note in order and omits absent fields', () => {
    render(<ToolCardBody card={TOOL_CARD_FIXTURES.loot} />)
    const [first, second] = screen.getAllByRole('listitem')
    expect(first).toHaveTextContent('Tarnished silver censer ×2 · 30 gpSmells of cedar.')
    expect(second).toHaveTextContent(/^Wax seal$/)
  })

  it('uses the original rules citation numbers in the expandable source list', async () => {
    render(<ToolCardBody card={TOOL_CARD_FIXTURES.rules} />)
    expect(screen.getByText(/Take half cover \[2\]/)).toHaveTextContent('Check the attack [4].')
    await userEvent.click(screen.getByText('2 sources'))
    const [first, second] = screen.getAllByRole('listitem')
    expect(first).toHaveTextContent(/^\[2\] Half cover/)
    expect(second).toHaveTextContent(/^\[4\] Attacks/)
  })

  it.each([
    ['loot', 'The offering box\n\nTarnished silver censer ×2 · 30 gp\nSmells of cedar.\n\nWax seal'],
    ['names', 'Names for the coast\n\nIlyra · A family name from the north.\nMeren'],
    ['hooks', 'Riverside hooks\n\n1. A missing bell\nThe ferryman wants someone to find it.'],
    ['rules', 'Using cover\n\nTake half cover [2].\nCheck the attack [4].\n\n[2] Half cover — Core Rules, p.34\n[4] Attacks — Core Rules, p.37'],
  ] as const)('copies plain text for the %s card', async (kind, expected) => {
    const user = userEvent.setup()
    const write = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
    try {
      render(<ToolCardBody card={TOOL_CARD_FIXTURES[kind]} />)
      const copy = screen.getByRole('button', { name: `Copy ${kind} card` })
      await user.click(copy)
      expect(write).toHaveBeenCalledExactlyOnceWith(expected)
      expect(screen.getByRole('status')).toHaveTextContent('Card copied.')
      expect(copy).toHaveFocus()
      expect(screen.queryByRole('textbox')).toBeNull()
    } finally {
      write.mockRestore()
    }
  })

  it.each([false, true])('keeps the text selectable after a delayed denial (moved focus: %s)', async (moves) => {
    const user = userEvent.setup()
    let deny: (reason: Error) => void = () => {}
    const write = vi.spyOn(navigator.clipboard, 'writeText')
      .mockReturnValue(new Promise((_, reject) => { deny = reject }))
    try {
      render(<><ToolCardBody card={TOOL_CARD_FIXTURES.names} /><button>Next</button></>)
      await user.click(screen.getByRole('button', { name: 'Copy names card' }))
      const next = screen.getByRole('button', { name: 'Next' })
      if (moves) await user.click(next)
      await act(async () => { deny(new Error('Clipboard denied')) })
      const text = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Card text' })
      expect(text).toHaveAttribute('readonly')
      expect(text.value).toContain('Ilyra')
      expect(screen.getByRole('status')).toHaveTextContent('Select the card text and copy it.')
      if (moves) {
        expect(next).toHaveFocus()
      } else {
        expect(text).toHaveFocus()
        expect(text.selectionStart).toBe(0)
        expect(text.selectionEnd).toBe(text.value.length)
      }
    } finally {
      write.mockRestore()
    }
  })

  it('treats all model-facing fields and source text as inert text', async () => {
    const literal = '<img src=x onerror=example> ![x](https://example.test/image) javascript:example'
    const cards: CardContent[] = [
      { card_kind: 'loot', loot: { title: literal, items: [{ name: literal, value: literal, note: literal }] } },
      { card_kind: 'names', names: { title: literal, entries: [{ name: literal, note: literal }] } },
      { card_kind: 'hooks', hooks: { title: literal, entries: [{ title: literal, text: literal }] } },
      { card_kind: 'rules', rules: { title: literal, answer: literal, citations: [
        { n: 2, source: { book: literal, chapter: literal, section: literal, entity: literal, page: null, snippet: literal } },
      ] } },
    ]
    const { container } = render(<>{cards.map((card) => <ToolCardBody key={card.card_kind} card={card} />)}</>)
    await userEvent.click(screen.getByText('1 source'))
    expect(screen.getAllByRole('heading', { level: 3, name: literal })).toHaveLength(4)
    expect(container).toHaveTextContent(literal)
    expect(container.querySelector('img, a, script, iframe, [onerror]')).toBeNull()
  })
})
