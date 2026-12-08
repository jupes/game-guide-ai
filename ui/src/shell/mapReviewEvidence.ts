import { z } from 'zod'

const MAX_IMAGE = 16 * 1024 * 1024
const MAX_JSON = 2 * 1024 * 1024
const MAX_SIDE = 8192
const MAX_PIXELS = 25_000_000
export const validMapLabel = (s: string): boolean => s.trim().length > 0 && [...s].length <= 256 &&
  !/\p{Cc}/u.test(s)
const spelling = z.string().refine(validMapLabel)
const coordinate = z.number().int().nonnegative().max(MAX_SIDE)
const box = z.tuple([coordinate, coordinate, coordinate, coordinate])
export type MapBox = z.infer<typeof box>
const schema = z.object({
  schema_version: z.literal(1),
  image_sha256: z.string().length(64).regex(/^[a-f0-9]{64}$/),
  width: coordinate.positive(),
  height: coordinate.positive(),
  words: z.array(z.object({ text: spelling, box })).max(10_000),
  suggestions: z.array(spelling).max(1000),
})
export type MapEvidence = z.infer<typeof schema>
export interface VerifiedMap { evidence: MapEvidence; bitmap: ImageBitmap }
export interface MapPin { label: string; boxes: MapBox[] }

function invalid(message: string): never { throw new Error(message) }

function dimensions(width: number, height: number): void {
  if (!width || !height || width > MAX_SIDE || height > MAX_SIDE || width * height > MAX_PIXELS) {
    invalid('Use a map up to 8192 pixels per side and 25 million pixels total.')
  }
}

export function readMapEvidence(json: string): MapEvidence {
  let value: unknown
  try { value = JSON.parse(json) } catch { invalid('Select a valid map evidence JSON file.') }
  const result = schema.safeParse(value)
  if (!result.success) invalid('The evidence does not match the map review format.')
  const evidence = result.data
  dimensions(evidence.width, evidence.height)
  for (const { box: [left, top, right, bottom] } of evidence.words) {
    if (left >= right || top >= bottom || right > evidence.width || bottom > evidence.height) {
      invalid('An OCR word has an empty box or falls outside the map.')
    }
  }
  return evidence
}

// Check the original raster before invoking a decoder. A rotated or mirrored original would
// put the OCR coordinates over different pixels, including rotations that preserve dimensions.
function checkExif(view: DataView): void {
  const malformed = 'The map has unreadable orientation metadata.'
  if (view.byteLength < 8) invalid(malformed)
  const order = view.getUint16(0)
  const little = order === 0x4949
  if ((!little && order !== 0x4d4d) || view.getUint16(2, little) !== 42) invalid(malformed)
  const start = view.getUint32(4, little)
  if (start < 8 || start + 2 > view.byteLength) invalid(malformed)
  const count = view.getUint16(start, little)
  if (start + 2 + 12 * count > view.byteLength) invalid(malformed)
  for (let i = 0; i < count; i++) {
    const at = start + 2 + 12 * i
    if (view.getUint16(at, little) !== 0x0112) continue
    if (view.getUint16(at + 2, little) !== 3 || view.getUint32(at + 4, little) !== 1) invalid(malformed)
    if (view.getUint16(at + 8, little) !== 1) invalid('Use an upright map and generate fresh evidence for it.')
  }
}

export function mapRasterSize(buffer: ArrayBuffer): { width: number; height: number } {
  const view = new DataView(buffer)
  const length = view.byteLength
  const malformed = 'Select an original PNG or JPEG map with a readable image header.'
  let width = 0, height = 0
  if (length >= 33 && view.getUint32(0) === 0x89504e47 && view.getUint32(4) === 0x0d0a1a0a) {
    if (view.getUint32(8) !== 13 || view.getUint32(12) !== 0x49484452) invalid(malformed)
    width = view.getUint32(16)
    height = view.getUint32(20)
    for (let at = 8; at < length;) {
      if (at + 12 > length) invalid(malformed)
      const size = view.getUint32(at)
      const kind = view.getUint32(at + 4)
      if (at + size + 12 > length) invalid(malformed)
      if (kind === 0x65584966) checkExif(new DataView(buffer, at + 8, size)) // eXIf
      if (kind === 0x6163544c) invalid('Select a still map image.') // acTL
      at += size + 12
    }
  } else if (length >= 4 && view.getUint16(0) === 0xffd8) {
    for (let at = 2; at < length;) {
      if (view.getUint8(at++) !== 0xff) invalid(malformed)
      while (at < length && view.getUint8(at) === 0xff) at++
      if (at + 3 > length) invalid(malformed)
      const marker = view.getUint8(at++)
      if (marker === 0xda || marker === 0xd9) break // start of scan or end
      const size = view.getUint16(at)
      if (size < 2 || at + size > length) invalid(malformed)
      if (marker === 0xe1 && size >= 8 && view.getUint32(at + 2) === 0x45786966 && view.getUint16(at + 6) === 0) {
        checkExif(new DataView(buffer, at + 8, size - 8))
      }
      if (marker >= 0xc0 && marker <= 0xc3) { // common sequential and progressive frame headers
        if (size < 8 || width !== 0) invalid(malformed)
        height = view.getUint16(at + 3)
        width = view.getUint16(at + 5)
      }
      at += size
    }
  } else invalid(malformed)
  dimensions(width, height)
  return { width, height }
}

export async function verifyMapPair(image: File, json: File, signal: AbortSignal): Promise<VerifiedMap> {
  if (!image.size || image.size > MAX_IMAGE) invalid('Select a PNG or JPEG up to 16 MiB.')
  if (!json.size || json.size > MAX_JSON) invalid('Select evidence JSON up to 2 MiB.')
  const [bytes, text] = await Promise.all([image.arrayBuffer(), json.text()])
  signal.throwIfAborted()
  const evidence = readMapEvidence(text)
  const { width, height } = mapRasterSize(bytes)
  if (width !== evidence.width || height !== evidence.height) invalid('The map dimensions do not match the evidence.')
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  const hash = Array.from(new Uint8Array(digest), (v) => v.toString(16).padStart(2, '0')).join('')
  if (hash !== evidence.image_sha256) invalid('The map fingerprint does not match the evidence.')
  signal.throwIfAborted()
  // Only the inspected local bytes reach the image decoder. No file name, URL or provider text can supply media.
  let bitmap: ImageBitmap
  try { bitmap = await createImageBitmap(new Blob([bytes]), { imageOrientation: 'none' }) }
  catch { invalid('The browser could not decode this map image.') }
  if (signal.aborted || bitmap.width !== width || bitmap.height !== height) {
    bitmap.close()
    signal.throwIfAborted()
    invalid('The decoded map dimensions do not match the evidence.')
  }
  return { bitmap, evidence }
}
