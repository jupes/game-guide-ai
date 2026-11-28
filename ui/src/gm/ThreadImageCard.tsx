import * as React from 'react'
import { createPortal } from 'react-dom'
import { Button } from '../ds/Button'
import { DialogTableStop } from '../shell/DialogTableStop'
import { wrapTab } from '../shell/focusTrap'
import { ImageViewerContext, ImageViewerSupersededContext } from '../shell/imageViewerContext'
import { isOpaqueId } from '../shell/workspaceFragment'
import type { AssetRef, Document, DocumentLink, ImageUse } from './contracts'
import { promoteTimelineEntry } from './documentApi'
import { assetPath } from './documentFields'
import { ImageDocumentPicker } from './ImageDocumentPicker'
import { readThreadImage } from './portraitApi'
import './ThreadImageCard.css'

export interface ImageCardScope {
  actorId: string
  conversationId: string
  onSaved: () => void
  acceptDocument?: (document: Document) => void
}

interface Props {
  campaignId: string
  assetId: string
  use: ImageUse
  knownAsset?: AssetRef
  entryId?: string | null
  scope?: ImageCardScope
  onOpen?: (document: DocumentLink) => void
  fetchImpl?: typeof fetch
}

export function ThreadImageCard(props: Props) {
  const { campaignId, assetId, entryId, scope } = props
  if (!isOpaqueId(campaignId) || !isOpaqueId(assetId) || (!props.knownAsset && !scope) ||
      (props.knownAsset && props.knownAsset.asset_id !== assetId)) return <p>This image is unavailable.</p>
  const key = JSON.stringify([scope?.actorId, campaignId, scope?.conversationId, entryId, assetId, props.use])
  return <ImageCard key={key} {...props} />
}

function ImageCard({ campaignId, assetId, use, knownAsset, entryId, scope, onOpen, fetchImpl = fetch }: Props) {
  const [asset, setAsset] = React.useState<AssetRef | null | undefined>(knownAsset)
  const [attempt, setAttempt] = React.useState(0)
  const [viewer, setViewer] = React.useState<'view' | 'link' | null>(null)
  const [message, setMessage] = React.useState('')
  const [saved, setSaved] = React.useState<{ link: DocumentLink; archived: boolean } | null>(null)
  const [saving, setSaving] = React.useState(false)
  const sending = React.useRef(false)
  const opener = React.useRef<HTMLElement | null>(null)
  const description = React.useId()
  const useLabel = React.useId()
  const fallback = React.useRef<HTMLButtonElement>(null)
  const focusRecovery = React.useRef(false)
  const linkButton = React.useRef<HTMLButtonElement>(null)
  const linked = React.useRef(false)
  const life = React.useRef<AbortController | null>(null)
  React.useLayoutEffect(() => {
    const controller = new AbortController()
    life.current = controller
    return () => controller.abort()
  }, [])
  React.useLayoutEffect(() => {
    if (asset === null && focusRecovery.current) {
      fallback.current?.focus()
      focusRecovery.current = false
    }
    if (viewer === 'view' && linked.current) {
      linkButton.current?.focus()
      linked.current = false
    }
  }, [asset, viewer])
  const request = React.useCallback<typeof fetch>(async (path, init) => {
    const signal = life.current!.signal
    signal.throwIfAborted()
    const response = await fetchImpl(path, { ...init, mode: 'same-origin', redirect: 'error', signal })
    signal.throwIfAborted()
    return response
  }, [fetchImpl])
  const path = assetPath(campaignId, assetId)
  const label = use === 'map' ? 'Map' : 'Portrait'
  const actions = scope !== undefined && Boolean(entryId)

  React.useEffect(() => {
    if (knownAsset && attempt === 0) return
    const controller = new AbortController()
    void readThreadImage(campaignId, assetId, controller.signal, fetchImpl).then(ref => {
      if (!controller.signal.aborted) setAsset(ref)
    })
    return () => controller.abort()
  }, [knownAsset, attempt, fetchImpl, campaignId, assetId])

  function open(trigger: HTMLElement, mode: 'view' | 'link') {
    opener.current = trigger
    setMessage('')
    setViewer(mode)
  }
  const close = React.useCallback(() => setViewer(null), [])
  const restoreFocus = React.useCallback(() => {
    const target = opener.current?.isConnected ? opener.current : fallback.current
    if (target && !target.closest('[inert]')) {
      target.focus({ preventScroll: true })
      return
    }
    // The shell releases its inert content in the render after unregistering the viewer.
    window.requestAnimationFrame(() => {
      if (document.activeElement !== document.body) return
      const connected = opener.current?.isConnected ? opener.current : fallback.current
      connected?.focus({ preventScroll: true })
    })
  }, [])

  async function save() {
    if (!entryId || !scope || sending.current) return
    if (saved) {
      close()
      onOpen?.(saved.link)
      return
    }
    const signal = life.current!.signal
    sending.current = true
    setSaving(true)
    setMessage('')
    try {
      const result = await promoteTimelineEntry(campaignId, scope.conversationId, entryId, 'handout', request)
      if (signal.aborted) return
      if (result.kind === 'ok') {
        const document = result.document
        setSaved({ archived: document.archived, link: { document_id: document.document_id, type: 'handout',
          library_category: 'documents', title: String(document.data.name) } })
        setMessage(document.archived ? 'The saved handout is archived.' : 'Saved as a handout.')
        scope.onSaved()
      } else if (result.kind === 'limit') setMessage('The account’s document storage is full.')
      else if (result.kind === 'throttled') setMessage('Please wait a moment before trying again.')
      else if (result.kind === 'unavailable') setMessage('This image is unavailable.')
      else setMessage('Couldn’t save this handout. Try again.')
    } finally {
      sending.current = false
      if (!signal.aborted) setSaving(false)
    }
  }

  function commands(inViewer: boolean) {
    if (!actions) return null
    let saveLabel = saving ? 'Saving…' : 'Save as handout'
    if (saved) saveLabel = onOpen ? (saved.archived ? 'Open archived handout' : 'Open handout') : 'Handout saved'
    return <div className="thread-image__actions">
      <Button variant="outlined" size="small" aria-disabled={saving || (saved !== null && !onOpen) || undefined}
        onClick={() => void save()}>{saveLabel}</Button>
      <Button ref={inViewer ? linkButton : undefined} variant="outlined" size="small" onClick={event => {
        if (inViewer) { setMessage(''); setViewer('link') }
        else open(event.currentTarget, 'link')
      }}>Link to document</Button>
    </div>
  }

  if (!asset) return <div className="thread-image">
    <p>{asset === undefined ? 'Loading image…' : 'This image is unavailable.'}</p>
    {asset === null && <Button ref={fallback} variant="text" size="small" onClick={() => {
      setAsset(undefined); setAttempt(value => value + 1)
    }}>Retry image</Button>}
  </div>

  function unavailable(event: React.SyntheticEvent<HTMLImageElement>) {
    const card = event.currentTarget.closest('.thread-image')
    focusRecovery.current = viewer !== null || card?.contains(document.activeElement) === true
    setViewer(null)
    setAsset(null)
    setSaved(null)
    setMessage('')
  }
  return <div className="thread-image">
    <strong id={useLabel} className="thread-image__use">{label}</strong>
    <button type="button" className="thread-image__preview" aria-label="Expand image" aria-describedby={`${useLabel} ${description}`} aria-haspopup="dialog"
      onClick={event => open(event.currentTarget, 'view')}>
      <img id={description} src={assetPath(campaignId, assetId, 'thumb')} alt={asset.alt} onError={unavailable} />
      <span>Expand image</span>
    </button>
    {commands(false)}
    {message && !viewer && <p role="status">{message}</p>}
    {viewer && <ImageViewer label={label} close={close} restoreFocus={restoreFocus}>
      <img className="thread-image__full" src={path} alt={asset.alt} onError={unavailable} />
      {viewer === 'link' && scope
        ? <ImageDocumentPicker campaignId={campaignId} asset={asset} request={request}
          resolveImage={knownAsset ? signal => readThreadImage(campaignId, assetId, signal, fetchImpl) : undefined}
          onConfirmed={document => {
            if (!life.current || life.current.signal.aborted) return
            scope.acceptDocument?.(document)
            scope.onSaved()
          }} onSaved={() => {
            setMessage('Image linked to document.')
            linked.current = true
            setViewer('view')
          }} />
        : commands(true)}
      {message && <p role="status">{message}</p>}
    </ImageViewer>}
  </div>
}

function ImageViewer({ label, close, restoreFocus, children }: {
  label: string; close: () => void; restoreFocus: () => void; children: React.ReactNode
}) {
  const title = React.useId()
  const dialog = React.useRef<HTMLDivElement>(null)
  const backdrop = React.useRef<HTMLDivElement>(null)
  const register = React.useContext(ImageViewerContext)
  const superseded = React.useContext(ImageViewerSupersededContext)
  const handingOff = React.useRef(false)
  React.useLayoutEffect(() => {
    if (superseded) {
      handingOff.current = true
      close()
    }
  }, [superseded, close])
  React.useLayoutEffect(() => {
    const element = dialog.current
    if (!element) return
    // The workspace leaves the live table controls operable. An embedded card
    // without that shell still needs to make its background inaccessible.
    const background = register ? null : document.getElementById('root') ?? document.getElementById('storybook-root')
    const wasInert = background?.inert
    if (background) background.inert = true
    register?.(element)
    if (!handingOff.current && !element.contains(document.activeElement)) element.focus({ preventScroll: true })
    return () => {
      register?.(current => current === element ? null : current)
      if (background) background.inert = wasInert ?? false
      if (!handingOff.current) restoreFocus()
    }
  }, [register, restoreFocus])
  React.useLayoutEffect(() => {
    const surface = backdrop.current
    const chrome = register && document.querySelector('.workspace-shell__chrome')
    const header = chrome?.querySelector('.app-header')
    if (!surface || !chrome || !header) return
    // A wrapping live strip and rotation both change where the viewer can start.
    const measure = () => surface.style.setProperty('--image-header-bottom', `${header.getBoundingClientRect().bottom}px`)
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    observer.observe(header)
    observer.observe(chrome)
    return () => observer.disconnect()
  }, [register])
  return createPortal(<div ref={backdrop} className="thread-image__backdrop">
    <div role="dialog" aria-modal="true" aria-labelledby={title} tabIndex={-1}
      className="thread-image__viewer" ref={dialog} onKeyDown={event => {
        if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close() }
        else wrapTab(event, event.currentTarget)
      }}>
      <header><h2 id={title} tabIndex={-1}>{label}</h2>
        <Button variant="text" size="small" onClick={close}>Close</Button></header>
      <DialogTableStop />
      {children}
    </div>
  </div>, document.body)
}
