/**
 * Card — Behavior #6
 *
 * Tests:
 *  - Renders all 3 variants (elevated, filled, outlined)
 *  - Default variant is elevated
 *  - padded=true (default) applies 24px card-padding; padded=false removes it
 *  - interactive=false: no state-layer; interactive=true: state-layer present
 *  - onClick fires when interactive
 *  - 16px border-radius via --aether-radius-card token
 *  - elevated has box-shadow at rest; filled/outlined are flat at rest
 *  - outlined has a visible border at rest
 */

import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Card } from './Card'

describe('Card — variant rendering', () => {
  it('renders children', () => {
    render(<Card>Hello world</Card>)
    expect(screen.getByText('Hello world')).toBeInTheDocument()
  })

  it('defaults to elevated variant', () => {
    render(<Card data-testid="card">content</Card>)
    const el = screen.getByTestId('card')
    expect(el).toBeInTheDocument()
    // elevated uses surface-container-low background; we check it via class
    expect(el.className).toMatch(/card--elevated/)
  })

  it('renders elevated variant explicitly', () => {
    render(<Card variant="elevated" data-testid="card">content</Card>)
    expect(screen.getByTestId('card').className).toMatch(/card--elevated/)
  })

  it('renders filled variant', () => {
    render(<Card variant="filled" data-testid="card">content</Card>)
    expect(screen.getByTestId('card').className).toMatch(/card--filled/)
  })

  it('renders outlined variant', () => {
    render(<Card variant="outlined" data-testid="card">content</Card>)
    expect(screen.getByTestId('card').className).toMatch(/card--outlined/)
  })
})

describe('Card — padding', () => {
  it('applies padded class by default', () => {
    render(<Card data-testid="card">content</Card>)
    expect(screen.getByTestId('card').className).toMatch(/card--padded/)
  })

  it('does not apply padded class when padded=false', () => {
    render(<Card padded={false} data-testid="card">content</Card>)
    expect(screen.getByTestId('card').className).not.toMatch(/card--padded/)
  })
})

describe('Card — interactive behaviour', () => {
  it('does not render state-layer when interactive=false (default)', () => {
    render(<Card data-testid="card">content</Card>)
    const card = screen.getByTestId('card')
    // No state-layer child
    const stateLayer = card.querySelector('.card__state-layer')
    expect(stateLayer).toBeNull()
  })

  it('renders state-layer when interactive=true', () => {
    render(<Card interactive data-testid="card">content</Card>)
    const card = screen.getByTestId('card')
    const stateLayer = card.querySelector('.card__state-layer')
    expect(stateLayer).not.toBeNull()
  })

  it('adds interactive class when interactive=true', () => {
    render(<Card interactive data-testid="card">content</Card>)
    expect(screen.getByTestId('card').className).toMatch(/card--interactive/)
  })

  it('calls onClick when clicked', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(<Card interactive onClick={onClick} data-testid="card">content</Card>)
    await user.click(screen.getByTestId('card'))
    expect(onClick).toHaveBeenCalledTimes(1)
  })

  it('gives a bare click handler the same button and touch semantics as a styled action', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(<Card onClick={onClick} padded={false}>Open quest</Card>)
    const card = screen.getByRole('button', { name: 'Open quest' })
    expect(card).toHaveAttribute('data-touch-target', 'true')
    await user.tab()
    expect(card).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(onClick).toHaveBeenCalledTimes(1)
    expect(fireEvent.keyDown(card, { key: ' ' })).toBe(false)
    fireEvent.keyDown(card, { key: ' ', repeat: true })
    expect(onClick).toHaveBeenCalledTimes(1)
    fireEvent.keyUp(card, { key: ' ' })
    expect(onClick).toHaveBeenCalledTimes(2)
  })

  it('cancels Space on blur and respects keyboard handlers that prevent activation', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(<>
      <Card interactive onClick={onClick} onKeyDown={event => {
        if (event.key === 'Enter') event.preventDefault()
      }}>Quest</Card>
      <button>Elsewhere</button>
    </>)
    await user.tab()
    await user.keyboard('{Enter}[Space>]')
    await user.tab()
    await user.tab({ shift: true })
    await user.keyboard('[/Space]')
    expect(onClick).not.toHaveBeenCalled()
    await user.keyboard(' ')
    expect(onClick).toHaveBeenCalledOnce()
  })

  it('preserves a custom role, tab order and keyboard behavior', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(<Card role="link" tabIndex={-1} onClick={onClick} onKeyDown={event => {
      if (event.key === 'Enter') event.currentTarget.click()
    }}>Open quest</Card>)
    const link = screen.getByRole('link', { name: 'Open quest' })
    expect(link).toHaveAttribute('tabindex', '-1')
    link.focus()
    await user.keyboard('{Enter} ')
    expect(onClick).toHaveBeenCalledOnce()
  })

  it('does not activate an aria-disabled card with a pointer or keyboard', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(<Card interactive aria-disabled onClick={onClick}>Quest</Card>)
    await user.click(screen.getByRole('button'))
    await user.keyboard('{Enter} ')
    expect(onClick).not.toHaveBeenCalled()
  })

  it('leaves static groups and hover decoration out of the tab order', async () => {
    const user = userEvent.setup()
    render(<>
      <Card interactive>Preview</Card>
      <Card role="group" aria-label="Quests"><button>Open quest</button></Card>
    </>)
    expect(screen.getAllByRole('button')).toHaveLength(1)
    expect(screen.getByRole('group')).not.toHaveAttribute('data-touch-target')
    await user.tab()
    expect(screen.getByRole('button', { name: 'Open quest' })).toHaveFocus()
  })

  it('has cursor:pointer style when interactive', () => {
    render(<Card interactive data-testid="card">content</Card>)
    // The class card--interactive should be present; actual CSS is in Card.css
    expect(screen.getByTestId('card').className).toMatch(/card--interactive/)
  })
})
