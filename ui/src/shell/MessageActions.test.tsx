import { act, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { CHAT_TEXT_MAX_CHARS } from '../gm/contracts'
import { MessageActions, type MessageActionsProps } from './MessageActions'

afterEach(() => vi.restoreAllMocks())

function actions(kind: MessageActionsProps['kind']) {
  return { kind, text: 'A **bold** line.\n\n  - two spaces  ', blocked: false, onSubmit: vi.fn(), onAnnounce: vi.fn() }
}

const button = (name: string) => screen.getByRole('button', { name })

describe('MessageActions', () => {
  it('edits a private draft, restores focus on Escape or Cancel, and submits only the revised prompt', async () => {
    const user = userEvent.setup()
    const props = actions('prompt')
    render(<MessageActions {...props} />)
    const edit = button('Edit prompt')
    await user.click(edit)
    const field = screen.getByRole('textbox', { name: 'Edited prompt' })
    expect(field).toHaveFocus()
    expect(field).toHaveValue(props.text)
    expect(button('Send edit')).toBeDisabled()
    await user.clear(field)
    await user.keyboard('Discard me{Escape}')
    expect(edit).toHaveFocus()
    expect(screen.queryByRole('textbox')).toBeNull()
    await user.click(edit)
    expect(screen.getByRole('textbox')).toHaveValue(props.text)
    await user.click(button('Cancel'))
    expect(edit).toHaveFocus()
    expect(props.onSubmit).not.toHaveBeenCalled()
    await user.click(edit)
    await user.clear(screen.getByRole('textbox'))
    await user.keyboard('  Revised{Enter}question  ')
    await user.click(button('Send edit'))
    expect(props.onSubmit).toHaveBeenCalledExactlyOnceWith('Revised\nquestion')
    expect(screen.queryByRole('textbox')).toBeNull()
  })

  it('rejects blank, oversized and blocked edits, counting astral characters once', () => {
    const props = actions('prompt')
    const view = render(<MessageActions {...props} />)
    fireEvent.click(button('Edit prompt'))
    const field = screen.getByRole('textbox')
    const send = button('Send edit')
    fireEvent.change(field, { target: { value: '  ' } })
    expect(send).toBeDisabled()
    const full = 'x'.repeat(CHAT_TEXT_MAX_CHARS - 1) + '🎲'
    fireEvent.change(field, { target: { value: full + '!' } })
    expect(send).toBeDisabled()
    expect(field).toHaveAttribute('aria-invalid', 'true')
    fireEvent.change(field, { target: { value: full } })
    expect(send).toBeEnabled()
    view.rerender(<MessageActions {...props} blocked />)
    expect(send).toBeDisabled()
    fireEvent.click(button('Cancel'))
    expect(button('Edit prompt')).toBeDisabled()
    expect(props.onSubmit).not.toHaveBeenCalled()
  })

  it('drops a pending edit on a text change or a different version with the same text', () => {
    const props = actions('prompt')
    const view = render(<MessageActions {...props} messageKey="first" />)
    fireEvent.click(button('Edit prompt'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'unsent' } })
    view.rerender(<MessageActions {...props} messageKey="second" />)
    expect(screen.queryByRole('textbox')).toBeNull()
    fireEvent.click(button('Edit prompt'))
    view.rerender(<MessageActions {...props} messageKey="second" text="Different" />)
    expect(screen.queryByRole('textbox')).toBeNull()
    expect(props.onSubmit).not.toHaveBeenCalled()
  })

  it('copies the raw Markdown even while submission is blocked, then allows regeneration', async () => {
    const user = userEvent.setup()
    const write = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
    const props = actions('answer')
    const view = render(<MessageActions {...props} blocked />)
    expect(button('Regenerate answer')).toBeDisabled()
    await user.click(button('Copy answer'))
    expect(write).toHaveBeenCalledExactlyOnceWith(props.text)
    expect(props.onAnnounce).toHaveBeenCalledExactlyOnceWith('Answer copied.')
    expect(screen.queryByRole('status')).toBeNull()
    view.rerender(<MessageActions {...props} />)
    await user.click(button('Regenerate answer'))
    expect(props.onSubmit).toHaveBeenCalledExactlyOnceWith(props.text)
    view.rerender(<MessageActions {...props} onSubmit={undefined} />)
    expect(screen.queryByRole('button', { name: 'Regenerate answer' })).toBeNull()
    expect(button('Copy answer')).toBeEnabled()
  })

  it.each([false, true])('offers manual copying after denial and respects an intervening focus change (%s)', async moved => {
    const user = userEvent.setup()
    let deny!: () => void
    vi.spyOn(navigator.clipboard, 'writeText').mockReturnValue(new Promise<void>((_, reject) => { deny = () => reject(new Error()) }))
    const props = actions('answer')
    render(<MessageActions {...props} />)
    await user.click(button('Copy answer'))
    if (moved) button('Regenerate answer').focus()
    await act(async () => deny())
    const field = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Answer text' })
    expect(field).toHaveValue(props.text)
    expect(field).toHaveAttribute('readonly')
    expect(moved ? button('Regenerate answer') : field).toHaveFocus()
    if (!moved) expect([field.selectionStart, field.selectionEnd]).toEqual([0, props.text.length])
    expect(props.onAnnounce).toHaveBeenCalledExactlyOnceWith('Select the answer text and copy it.')
    expect(screen.queryByRole('status')).toBeNull()
  })

  it.each(['unmount', 'text', 'version', 'retry'])('ignores a clipboard result superseded by %s', async change => {
    const user = userEvent.setup()
    let finish!: () => void
    vi.spyOn(navigator.clipboard, 'writeText').mockReturnValueOnce(new Promise<void>(resolve => { finish = resolve }))
      .mockResolvedValue()
    const props = actions('answer')
    const view = render(<MessageActions {...props} messageKey="a" />)
    await user.click(button('Copy answer'))
    if (change === 'unmount') view.unmount()
    if (change === 'text') view.rerender(<MessageActions {...props} messageKey="a" text="Next" />)
    if (change === 'version') view.rerender(<MessageActions {...props} messageKey="b" />)
    if (change === 'retry') await user.click(button('Copy answer'))
    await act(async () => finish())
    expect(props.onAnnounce).toHaveBeenCalledTimes(change === 'retry' ? 1 : 0)
  })

  it.each(['prompt', 'answer'] as const)('keeps %s navigation keyboard reachable at the boundaries', async kind => {
    const user = userEvent.setup()
    const props = actions(kind)
    const variants = { count: 3, index: 1, select: vi.fn() }
    const view = render(<MessageActions {...props} variants={variants} />)
    expect(screen.getByText('2 / 3')).toBeVisible()
    await user.tab()
    expect(button(`Previous ${kind}`)).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(variants.select).toHaveBeenLastCalledWith(0)
    await user.tab()
    await user.keyboard(' ')
    expect(variants.select).toHaveBeenLastCalledWith(2)
    view.rerender(<MessageActions {...props} text="Last" variants={{ ...variants, index: 2 }} />)
    expect(button(`Next ${kind}`)).toHaveFocus()
    expect(button(`Next ${kind}`)).toHaveAttribute('aria-disabled', 'true')
    await user.keyboard('{Enter}')
    view.rerender(<MessageActions {...props} blocked variants={variants} />)
    await user.click(button(`Previous ${kind}`))
    expect(variants.select).toHaveBeenCalledTimes(2)
  })

  it('leaves only navigation on an empty answer and omits a lone empty row', () => {
    const props = { ...actions('answer'), text: '', onSubmit: undefined }
    const view = render(<MessageActions {...props} />)
    expect(view.container).toBeEmptyDOMElement()
    view.rerender(<MessageActions {...props} variants={{ count: 2, index: 0, select: vi.fn() }} />)
    expect(screen.getAllByRole('button')).toEqual([button('Previous answer'), button('Next answer')])
    expect(button('Previous answer')).toHaveAttribute('aria-disabled', 'true')
  })
})
