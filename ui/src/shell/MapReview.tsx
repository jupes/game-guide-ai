import * as React from 'react'
import { downloadText } from '../downloadText'
import { Button } from '../ds/Button'
import { LibraryDialog } from './LibraryDialog'
import { verifyMapPair, validMapLabel, type MapBox, type MapPin, type VerifiedMap } from './mapReviewEvidence'
import './MapReview.css'

/** The panel keys this entry to its GM scope. Closing either surface drops both files and all pins. */
export function MapReview(): React.JSX.Element {
  const [open, setOpen] = React.useState(false)
  return <>
    <button type="button" className="map-review-entry library-dialog__button" onClick={() => setOpen(true)}>Map review</button>
    {open && <MapReviewDialog onClose={() => setOpen(false)} />}
  </>
}

function MapReviewDialog({ onClose }: { onClose(): void }): React.JSX.Element {
  const [image, setImage] = React.useState<File | null>(null)
  const [json, setJson] = React.useState<File | null>(null)
  const [map, setMap] = React.useState<VerifiedMap | null>(null)
  const [error, setError] = React.useState<string | null>(null)
  const [pins, setPins] = React.useState<MapPin[]>([])
  function replaceFile(kind: 'image' | 'json', file: File | null): void {
    if (file === (kind === 'image' ? image : json)) return
    setMap(null)
    setPins([])
    setError(null)
    if (kind === 'image') setImage(file)
    else setJson(file)
  }
  React.useEffect(() => {
    if (!image || !json) return
    const controller = new AbortController()
    let bitmap: ImageBitmap | undefined
    void verifyMapPair(image, json, controller.signal).then(result => {
      if (controller.signal.aborted) { result.bitmap.close(); return }
      bitmap = result.bitmap
      setMap(result)
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : 'Could not read the selected files.')
    })
    return () => { controller.abort(); bitmap?.close() }
  }, [image, json])

  function exportPins(): void {
    if (!map || !pins.length) return
    const { image_sha256, width, height } = map.evidence
    downloadText('reviewed-map-pins.json', 'application/json', JSON.stringify({ schema_version: 1, image_sha256, width, height, pins }, null, 2))
  }
  return <LibraryDialog heading="Map review" body="Choose the original map and its evidence file. Both stay in this browser. Download confirmed pins before changing files or closing the review."
    initialFocus="dialog" showTableStop cancelLabel="Close review" confirmLabel="Download confirmed pins" confirmDisabled={!pins.length}
    onCancel={onClose} onConfirm={exportPins} busy={false} error={error}>
    <div className="map-review">
      <label>Original map (PNG or JPEG)<input type="file" accept="image/png,image/jpeg" onChange={e => replaceFile('image', e.target.files?.[0] ?? null)} /></label>
      <label>Map evidence (JSON)<input type="file" accept=".json,application/json" onChange={e => replaceFile('json', e.target.files?.[0] ?? null)} /></label>
      {image && json && !map && !error && <p role="status">Checking map and evidence…</p>}
      {map && <ReviewWords map={map} pins={pins} setPins={setPins} />}
    </div>
  </LibraryDialog>
}

const PAGE_SIZE = 30

function ReviewWords({ map, pins, setPins }: {
  map: VerifiedMap; pins: MapPin[]; setPins: React.Dispatch<React.SetStateAction<MapPin[]>>
}): React.JSX.Element {
  const { evidence } = map
  const [label, setLabel] = React.useState('')
  const [filter, setFilter] = React.useState('')
  const [page, setPage] = React.useState(0)
  const [selection, setSelection] = React.useState<number[]>([])
  const [overview, setOverview] = React.useState(false)
  const [previewReady, setPreviewReady] = React.useState<boolean | null>(null)
  const needle = filter.trim().toLowerCase()
  const matches = evidence.words.flatMap(({ text }, i) => text.toLowerCase().includes(needle) ? [i] : [])
  const words = React.useMemo(() => selection.map(i => evidence.words[i]), [selection, evidence])
  const boxes = React.useMemo(() => words.map(word => word.box), [words])
  const suggestionMatches = evidence.suggestions.filter(s => s.toLowerCase().includes(label.trim().toLowerCase()))
  const duplicate = pins.some(pin => pin.label === label.trim() && pin.boxes.length === boxes.length &&
    pin.boxes.every((box, i) => box === boxes[i]))
  const canConfirm = previewReady === true && validMapLabel(label) && boxes.length > 0 && !duplicate && pins.length < 1000
  function toggle(index: number): void {
    const next = selection.includes(index) ? selection.filter(i => i !== index) : [...selection, index]
    if (label === '' || label === words.map(w => w.text).join(' ')) setLabel(next.map(i => evidence.words[i].text).join(' '))
    setSelection(next)
    setOverview(false)
  }
  function confirmPin(): void {
    if (!canConfirm) return
    setPins([...pins, { label: label.trim(), boxes }])
    setLabel('')
    setSelection([])
    setOverview(false)
  }
  return <div className="map-review" onKeyDown={e => {
    // In the surrounding library dialog, editing or searching must not implicitly submit a download.
    if (e.key === 'Enter' && e.target instanceof HTMLInputElement && ['search', 'text'].includes(e.target.type)) e.preventDefault()
  }}>
    <label>Pin label<input type="text" value={label} onChange={e => setLabel(e.target.value)} maxLength={512} /></label>
    {label.length > 0 && !validMapLabel(label) && <p>Use a label of 1 to 256 characters on one line.</p>}
    {evidence.suggestions.length > 0 && <label>Gemini suggestions matching the pin label
      <select value="" onChange={e => setLabel(e.target.value)}>
        <option value="">{suggestionMatches.length ? 'Choose a spelling' : 'No matching suggestions'}</option>
        {suggestionMatches.map((s, index) => <option value={s} key={index}>{s}</option>)}
      </select>
    </label>}
    <fieldset><legend>Locate the label on the original</legend>
      <label>Find OCR words<input type="search" value={filter} onChange={e => { setFilter(e.target.value); setPage(0) }} maxLength={512} /></label>
      <p>Select each word or fragment in reading order. Coordinates are pixels from the top left.</p>
      <div className="map-review__words">{matches.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map(i => {
        const word = evidence.words[i]
        return <label key={i}><input type="checkbox" checked={selection.includes(i)} disabled={!selection.includes(i) && selection.length >= 64}
          onChange={() => toggle(i)} /><span>{word.text} <small>({word.box[0]}, {word.box[1]})</small></span></label>
      })}</div>
      {!matches.length && <p>No matching OCR words.</p>}
      {selection.length >= 64 && <p>A pin can include up to 64 words.</p>}
      {matches.length > PAGE_SIZE && <div className="map-review__pages">
        <Button variant="text" disabled={!page} onClick={() => setPage(page - 1)}>Previous words</Button>
        <span>{page + 1} / {Math.ceil(matches.length / PAGE_SIZE)}</span>
        <Button variant="text" disabled={(page + 1) * PAGE_SIZE >= matches.length} onClick={() => setPage(page + 1)}>Next words</Button>
      </div>}
    </fieldset>
    <MapRegion map={map} boxes={boxes} overview={overview} onReady={setPreviewReady} />
    {previewReady === false && <p role="alert">The original map preview is unavailable. Reopen the review to try again.</p>}
    {words.length > 0 && <>
      <p>Selected words: {words.map(w => w.text).join(' · ')}</p>
      <label className="map-review__check"><input type="checkbox" checked={overview} onChange={e => setOverview(e.target.checked)} /> Show on full map</label>
    </>}
    <button type="button" className="library-dialog__button" disabled={!canConfirm} onClick={confirmPin}>Confirm pin</button>
    <p role="status">{pins.length} confirmed {pins.length === 1 ? 'pin' : 'pins'}{pins.length >= 1000 && ' (review limit reached)'}</p>
    {pins.length > 0 && <ul className="map-review__pins">{pins.map((pin, i) => <li key={i}>
      <span>{pin.label} <small>({pin.boxes[0][0]}, {pin.boxes[0][1]})</small></span>
      <Button variant="text" aria-label={`Remove ${pin.label}`} onClick={() => setPins(pins.filter((_, index) => index !== i))}>Remove</Button>
    </li>)}</ul>}
  </div>
}

function MapRegion({ map, boxes, overview, onReady }: {
  map: VerifiedMap; boxes: MapBox[]; overview: boolean; onReady(value: boolean): void
}): React.JSX.Element {
  const ref = React.useRef<HTMLCanvasElement>(null)
  const { width, height } = map.evidence
  React.useLayoutEffect(() => {
    const canvas = ref.current
    const ctx = canvas?.getContext('2d')
    if (!canvas || !ctx) { onReady(false); return }
    let left = 0, top = 0, right = width, bottom = height
    if (boxes.length && !overview) {
      left = Math.min(...boxes.map(b => b[0]))
      top = Math.min(...boxes.map(b => b[1]))
      right = Math.max(...boxes.map(b => b[2]))
      bottom = Math.max(...boxes.map(b => b[3]))
      const pad = Math.max(8, (bottom - top) / 2)
      left = Math.max(0, left - pad); top = Math.max(0, top - pad)
      right = Math.min(width, right + pad); bottom = Math.min(height, bottom + pad)
    }
    const scale = Math.min(900 / (right - left), 450 / (bottom - top))
    canvas.width = Math.max(1, Math.round((right - left) * scale))
    canvas.height = Math.max(1, Math.round((bottom - top) * scale))
    try {
      ctx.drawImage(map.bitmap, left, top, right - left, bottom - top, 0, 0, canvas.width, canvas.height)
    } catch {
      onReady(false)
      return
    }
    for (const [x, y, x2, y2] of boxes) {
      for (const [color, line] of [['#161616', 5], ['#ffdc67', 2]] as const) {
        ctx.strokeStyle = color
        ctx.lineWidth = line
        ctx.strokeRect((x - left) * scale, (y - top) * scale, (x2 - x) * scale, (y2 - y) * scale)
      }
    }
    const lost = () => onReady(false)
    canvas.addEventListener('contextlost', lost)
    onReady(!ctx.isContextLost?.())
    return () => canvas.removeEventListener('contextlost', lost)
  }, [map, boxes, overview, width, height, onReady])
  const caption = boxes.length && !overview ? 'Enlarged original map region' : 'Original map overview'
  return <figure><canvas ref={ref} role="img" aria-label={caption} /><figcaption>{caption}</figcaption></figure>
}
