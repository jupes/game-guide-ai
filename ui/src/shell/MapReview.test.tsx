import { act, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import * as download from '../downloadText'
import * as evidence from './mapReviewEvidence'
import { MapReview } from './MapReview'

afterEach(() => { vi.restoreAllMocks() })

function verified(): evidence.VerifiedMap {
  return {
    bitmap: { width: 120, height: 60, close: vi.fn() } as unknown as ImageBitmap,
    evidence: {
      schema_version: 1, image_sha256: 'a'.repeat(64), width: 120, height: 60,
      words: [{ text: 'Dry', box: [2, 4, 10, 12] }, { text: 'Dock', box: [12, 4, 28, 12] }],
      suggestions: ['Hidden name', 'Dry Dock'],
    },
  }
}
function selectFile(label: string, name: string): void {
  fireEvent.change(screen.getByLabelText(label), { target: { files: [new File(['test'], name)] } })
}

it('downloads only confirmed spelling and source boxes, and discards them on replacement', async () => {
  const map = verified()
  vi.spyOn(evidence, 'verifyMapPair').mockResolvedValueOnce(map).mockRejectedValueOnce(new Error('Fingerprint mismatch'))
  const save = vi.spyOn(download, 'downloadText').mockImplementation(() => {})
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage: vi.fn(), strokeRect: vi.fn(), isContextLost: () => false,
  } as unknown as CanvasRenderingContext2D)
  const user = userEvent.setup()
  render(<MapReview />)
  await user.click(screen.getByRole('button', { name: 'Map review' }))
  selectFile('Original map (PNG or JPEG)', 'map.png')
  selectFile('Map evidence (JSON)', 'map.json')
  await screen.findByRole('img', { name: 'Original map overview' })
  const saveButton = screen.getByRole('button', { name: 'Download confirmed pins' })
  await user.click(screen.getByRole('checkbox', { name: 'Dry (2, 4)' }))
  await user.click(screen.getByRole('checkbox', { name: 'Dock (12, 4)' }))
  const label = screen.getByLabelText('Pin label')
  expect(label).toHaveValue('Dry Dock')
  await user.clear(label)
  await user.type(label, 'Drydock')
  await user.click(saveButton)
  expect(save).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: 'Confirm pin' }))
  await user.click(screen.getByRole('checkbox', { name: 'Dry (2, 4)' }))
  await user.click(saveButton)
  expect(save).toHaveBeenCalledOnce()
  const [name, type, json] = save.mock.calls[0]
  expect([name, type]).toEqual(['reviewed-map-pins.json', 'application/json'])
  expect(JSON.parse(json)).toEqual({
    schema_version: 1, image_sha256: map.evidence.image_sha256, width: 120, height: 60,
    pins: [{ label: 'Drydock', boxes: [[2, 4, 10, 12], [12, 4, 28, 12]] }],
  })
  selectFile('Original map (PNG or JPEG)', 'other.png')
  expect(await screen.findByRole('alert')).toHaveTextContent('Fingerprint mismatch')
  expect(map.bitmap.close).toHaveBeenCalledOnce()
  expect(saveButton).toHaveAttribute('aria-disabled', 'true')
  expect(screen.queryByText('Drydock')).toBeNull()
})

it('drops an older successful load even when it finishes after the replacement', async () => {
  const old = verified()
  let resolve!: (value: evidence.VerifiedMap) => void
  vi.spyOn(evidence, 'verifyMapPair').mockImplementationOnce(() => new Promise(r => { resolve = r }))
    .mockRejectedValueOnce(new Error('Wrong map'))
  render(<MapReview />)
  await userEvent.click(screen.getByRole('button', { name: 'Map review' }))
  selectFile('Original map (PNG or JPEG)', 'first.png')
  selectFile('Map evidence (JSON)', 'map.json')
  selectFile('Original map (PNG or JPEG)', 'second.png')
  await screen.findByRole('alert')
  await act(async () => resolve(old))
  expect(old.bitmap.close).toHaveBeenCalledOnce()
  expect(screen.queryByRole('img')).toBeNull()
  expect(screen.getByRole('alert')).toHaveTextContent('Wrong map')
})

it.each(['missing context', 'failed draw', 'context loss'])('prevents confirmation after %s', async failure => {
  vi.spyOn(evidence, 'verifyMapPair').mockResolvedValue(verified())
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(failure === 'missing context' ? null : {
    drawImage: () => { if (failure === 'failed draw') throw new Error('Decode failed') },
    strokeRect: vi.fn(), isContextLost: () => false,
  } as unknown as CanvasRenderingContext2D)
  render(<MapReview />)
  await userEvent.click(screen.getByRole('button', { name: 'Map review' }))
  selectFile('Original map (PNG or JPEG)', 'map.png')
  selectFile('Map evidence (JSON)', 'map.json')
  await userEvent.click(await screen.findByRole('checkbox', { name: 'Dry (2, 4)' }))
  if (failure === 'context loss') {
    expect(screen.getByRole('button', { name: 'Confirm pin' })).toBeEnabled()
    fireEvent(screen.getByRole('img'), new Event('contextlost'))
  }
  expect(screen.getByLabelText('Pin label')).toHaveValue('Dry')
  expect(screen.getByRole('alert')).toHaveTextContent('preview is unavailable')
  expect(screen.getByRole('button', { name: 'Confirm pin' })).toBeDisabled()
  expect(screen.getByRole('button', { name: 'Download confirmed pins' })).toHaveAttribute('aria-disabled', 'true')
})
