import type { Meta, StoryObj } from '@storybook/react-vite'
import { expect, userEvent, within } from 'storybook/test'
import { MapReview } from './MapReview'

const meta = { title: 'Shell/MapReview', component: MapReview } satisfies Meta<typeof MapReview>
export default meta
type Story = StoryObj<typeof meta>

export const ConfirmMapLabel: Story = {
  play: async ({ canvasElement }) => {
    const ui = within(canvasElement)
    await userEvent.click(ui.getByRole('button', { name: 'Map review' }))
    const dialog = within(ui.getByRole('dialog'))
    const original = document.createElement('canvas')
    original.width = 384
    original.height = 192
    const context = original.getContext('2d')!
    context.fillStyle = '#eeddb5'
    context.fillRect(0, 0, original.width, original.height)
    context.fillStyle = '#183547'
    context.font = '16px sans-serif'
    context.fillText('Mica Quay', 30, 70)
    const blob = await new Promise<Blob>((resolve, reject) => original.toBlob(b => b ? resolve(b) : reject(new Error('Missing PNG'))))
    const digest = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer())
    const image_sha256 = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('')
    const evidence = {
      schema_version: 1, image_sha256, width: 384, height: 192,
      words: [{ text: 'Mica', box: [30, 54, 64, 73] }, { text: 'Ouay', box: [68, 54, 110, 73] }],
      suggestions: ['Mica Quay', 'Mist Ridge'],
    }
    await userEvent.upload(dialog.getByLabelText('Original map (PNG or JPEG)'), new File([blob], 'map.png', { type: 'image/png' }))
    await userEvent.upload(dialog.getByLabelText('Map evidence (JSON)'), new File([JSON.stringify(evidence)], 'map.json', { type: 'application/json' }))
    await expect(await dialog.findByRole('img', { name: 'Original map overview' })).toBeVisible()
    const download = dialog.getByRole('button', { name: 'Download confirmed pins' })
    await expect(download).toHaveAttribute('aria-disabled', 'true')
    await userEvent.type(dialog.getByLabelText('Pin label'), 'Mic')
    await expect(dialog.queryByRole('option', { name: 'Mist Ridge' })).not.toBeInTheDocument()
    await userEvent.selectOptions(dialog.getByRole('combobox'), 'Mica Quay')
    await userEvent.click(dialog.getByRole('checkbox', { name: 'Mica (30, 54)' }))
    await userEvent.type(dialog.getByRole('searchbox'), 'oua')
    await userEvent.click(dialog.getByRole('checkbox', { name: 'Ouay (68, 54)' }))
    const crop = dialog.getByRole('img', { name: 'Enlarged original map region' }) as HTMLCanvasElement
    // The margin around the enlarged source region contains the original map background.
    const rgba = crop.getContext('2d')!.getImageData(1, 1, 1, 1).data
    await expect(Array.from(rgba)).toEqual([238, 221, 181, 255])
    await expect(download).toHaveAttribute('aria-disabled', 'true')
    await userEvent.click(dialog.getByRole('button', { name: 'Confirm pin' }))
    await expect(dialog.getByRole('status')).toHaveTextContent('1 confirmed pin')
    await expect(download).not.toHaveAttribute('aria-disabled')
    await userEvent.click(dialog.getByRole('button', { name: 'Remove Mica Quay' }))
    await expect(download).toHaveAttribute('aria-disabled', 'true')
  },
}
