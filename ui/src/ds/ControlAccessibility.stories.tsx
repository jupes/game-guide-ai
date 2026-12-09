import type { Meta, StoryObj } from '@storybook/react-vite'
import { expect, fn } from 'storybook/test'
import { tabTo } from '../../.storybook/keyboard'
import { Button } from './Button'
import { Card } from './Card'
import { Chip } from './Chip'
import { IconButton } from './IconButton'
import { Switch } from './Switch'
import { TextField } from './TextField'

const meta = {
  title: 'Aetheril/Control accessibility',
  parameters: { layout: 'padded' },
} satisfies Meta
export default meta
type Story = StoryObj<typeof meta>

function Controls() {
  const activate = fn()
  return (
    <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 16 }}>
      <span aria-hidden="true" data-gold="" style={{ color: 'var(--md-sys-color-secondary)' }} />
      <Button size="small">A</Button>
      <Button size="medium">Save</Button>
      <Button size="large">Continue</Button>
      <IconButton size="small" icon="menu" ariaLabel="Menu" />
      <IconButton size="medium" icon="send" ariaLabel="Send" />
      <IconButton size="large" icon="settings" ariaLabel="Settings" />
      <Switch ariaLabel="Use dark theme" onChange={activate} />
      <Chip label="A" onClick={activate} />
      <Chip label="Rules" type="filter" selected onClick={activate} />
      <Chip label="Suggest" type="suggestion" onClick={activate} />
      <Chip label="Travel" type="input" onClick={activate} onRemove={activate} />
      <Card interactive padded={false} onClick={activate}>Map</Card>
      <TextField label="Name" />
      <TextField label="Location" variant="filled" leadingIcon="search" />
      <TextField label="Notes" multiline rows={1} autoGrow />
    </div>
  )
}

// Measure the actual focusable elements. A padded parent can look large enough
// even when taps around its input or the chip's remove button miss the target.
export const Light: Story = {
  render: () => <Controls />,
  globals: { theme: 'light' },
  play: async ({ canvasElement }) => {
    const gold = getComputedStyle(canvasElement.querySelector('[data-gold]')!).color
    const controls = canvasElement.querySelectorAll<HTMLElement>(
      'button, [role="button"], input, textarea',
    )
    await expect(controls).toHaveLength(16)
    for (const control of controls) {
      await tabTo(control)
      await expect(control.matches(':focus-visible')).toBe(true)
      const box = control.getBoundingClientRect()
      await expect(box.width).toBeGreaterThanOrEqual(44)
      await expect(box.height).toBeGreaterThanOrEqual(44)
      // Switch draws around its track, and text fields around the whole row.
      const ring = control.querySelector('.aether-switch') ?? control.closest('.aether-field__row') ?? control
      const style = getComputedStyle(ring)
      await expect(style.outlineStyle).toBe('solid')
      await expect(style.outlineWidth).toBe('3px')
      await expect(style.outlineColor).toBe(gold)
    }
  },
}

export const Dark: Story = { ...Light, globals: { theme: 'dark' } }
