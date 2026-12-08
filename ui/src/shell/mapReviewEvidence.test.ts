import { describe, expect, it, vi } from 'vitest'
import { createHash } from 'node:crypto'
import { mapRasterSize, readMapEvidence, verifyMapPair } from './mapReviewEvidence'

const png = Uint8Array.from(Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGNsYGhgwAaYsIoOWgkAzQgBEJwaof4AAAAASUVORK5CYII=', 'base64'))
const record = {
  schema_version: 1, image_sha256: createHash('sha256').update(png).digest('hex'), width: 8, height: 8,
  words: [{ text: 'Quay', box: [1, 2, 5, 4] }], suggestions: ['Quay'],
}
const jsonFile = (value: unknown) => new File([JSON.stringify(value)], 'evidence.json')
const signal = () => new AbortController().signal
const jpeg = (orientation: number) => Uint8Array.from([
  0xff, 0xd8, 0xff, 0xe1, 0, 34, 69, 120, 105, 102, 0, 0, // Exif APP1
  73, 73, 42, 0, 8, 0, 0, 0, 1, 0, 18, 1, 3, 0, 1, 0, 0, 0, orientation, 0, 0, 0, 0, 0, 0, 0,
  0xff, 0xc2, 0, 8, 8, 0, 8, 0, 8, 1, 0xff, 0xda, 0, 2,
])

describe('original map and evidence checks', () => {
  it('accepts a bounded, hash-bearing report with pixel geometry', () => {
    expect(readMapEvidence(JSON.stringify(record))).toEqual(record)
    expect(mapRasterSize(png.buffer)).toEqual({ width: 8, height: 8 })
    expect(mapRasterSize(jpeg(1).buffer)).toEqual({ width: 8, height: 8 })
  })

  it.each([
    { schema_version: 2 }, { image_sha256: 'A'.repeat(64) }, { width: 0 }, { height: 8193 }, { width: 6000, height: 6000 },
    { suggestions: Array(1001).fill('a') }, { suggestions: ['a'.repeat(257)] }, { words: Array(10_001).fill(record.words[0]) },
    { words: [{ text: 'X', box: [3, 0, 2, 1] }] }, { words: [{ text: 'X', box: [0, 2, 1, 2] }] },
    { words: [{ text: 'X', box: [0, 1, 9, 3] }] }, { words: [{ text: 'X', box: [0.5, 1, 3, 2] }] },
  ])('rejects an incompatible report %#', patch => {
    expect(() => readMapEvidence(JSON.stringify({ ...record, ...patch }))).toThrow()
  })
  it('checks magic bytes, embedded dimensions and orientation before decoding', () => {
    expect(() => mapRasterSize(new TextEncoder().encode('<svg/>').buffer)).toThrow(/PNG or JPEG/)
    const huge = png.slice()
    new DataView(huge.buffer).setUint32(16, 70000)
    expect(() => mapRasterSize(huge.buffer)).toThrow(/8192/)
    expect(() => mapRasterSize(jpeg(3).buffer)).toThrow(/upright/)
    const bad = jpeg(1)
    bad[16] = 240 // TIFF IFD offset is out of the APP1 segment
    expect(() => mapRasterSize(bad.buffer)).toThrow(/metadata/)
  })
  it('refuses large files, mismatched dimensions and mismatched fingerprints before decode', async () => {
    const decode = vi.stubGlobal('createImageBitmap', vi.fn())
    try {
      const image = new File([png], 'map.png')
      await expect(verifyMapPair({ size: 16 * 1024 ** 2 + 1 } as File, jsonFile(record), signal())).rejects.toThrow(/16 MiB/)
      await expect(verifyMapPair(image, { size: 2 * 1024 ** 2 + 1 } as File, signal())).rejects.toThrow(/2 MiB/)
      await expect(verifyMapPair(image, jsonFile({ ...record, width: 9 }), signal())).rejects.toThrow(/dimensions/)
      await expect(verifyMapPair(image, jsonFile({ ...record, image_sha256: '0'.repeat(64) }), signal())).rejects.toThrow(/fingerprint/)
      expect(createImageBitmap).not.toHaveBeenCalled()
    } finally { decode.unstubAllGlobals() }
  })
  it('releases a decoded bitmap if the GM switches away while it is being decoded', async () => {
    const close = vi.fn()
    const controller = new AbortController()
    vi.stubGlobal('createImageBitmap', () => {
      controller.abort()
      return Promise.resolve({ width: 8, height: 8, close })
    })
    try {
      await expect(verifyMapPair(new File([png], 'map.png'), jsonFile(record), controller.signal)).rejects.toMatchObject({ name: 'AbortError' })
      expect(close).toHaveBeenCalledOnce()
    } finally { vi.unstubAllGlobals() }
  })
})
