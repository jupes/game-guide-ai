import { act, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { liveFixture, pictureFixture } from '../gm/revealFixtures'
import { defaultWorkbenchRoute, live, mountSelected } from '../testing/workbenchHarness'
import { LibraryDialog } from './LibraryDialog'

afterEach(() => {
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
})

it.each(['Stop', 'Cancel', 'blur'] as const)('keeps modal keyboard ownership after a peer Stop (focus at %s)', async where => {
  let state = pictureFixture({ table: liveFixture('doc_a', ['name']) })
  const { server } = await mountSelected(() =>
    <LibraryDialog heading="New document" confirmLabel="Create" cancelLabel="Cancel" busy={false}
      initialFocus="cancel" onConfirm={vi.fn()} onCancel={vi.fn()} />, {
    route: call => call.method === 'GET' && call.url.endsWith('/reveals')
      ? { status: 200, body: { schema_version: 1, state } } : defaultWorkbenchRoute(call),
  })
  const dialog = screen.getByRole('dialog', { name: 'New document' })
  const stop = await within(dialog).findByRole('button', { name: 'Stop all table sharing' })
  const cancel = within(dialog).getByRole('button', { name: 'Cancel' })
  stop.focus()
  if (where === 'Cancel') cancel.focus()
  if (where === 'blur') stop.blur()

  state = pictureFixture({ epoch: 4 })
  state.slots[0].seq = 2
  await act(() => live.reveals.refresh())
  expect(stop).not.toBeInTheDocument()
  expect(server.calls.some(call => call.method === 'POST' && call.url.endsWith('/stop'))).toBe(false)
  if (where === 'Stop') {
    expect(dialog).toHaveFocus()
    await userEvent.setup().keyboard('{Shift>}{Tab}{/Shift}')
    expect(within(dialog).getByRole('button', { name: 'Create' })).toHaveFocus()
  } else {
    expect(where === 'Cancel' ? cancel : document.body).toHaveFocus()
  }
})
