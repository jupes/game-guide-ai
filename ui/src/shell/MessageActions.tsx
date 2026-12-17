import { useLayoutEffect, useRef, useState } from 'react'
import { Button } from '../ds/Button'
import { CHAT_TEXT_MAX_CHARS, codePointLength } from '../gm/contracts'
import './MessageActions.css'

export interface MessageActionsProps {
  kind: 'prompt' | 'answer'
  text: string
  blocked: boolean
  /** Opaque version identity, including when two variants have identical text. */
  messageKey?: string
  onSubmit?: (text: string) => void
  onAnnounce: (text: string) => void
  variants?: { index: number; count: number; select: (index: number) => void }
}

function EditPrompt({ text, blocked, onSubmit }: Required<Pick<MessageActionsProps, 'text' | 'blocked' | 'onSubmit'>>) {
  const [draft, setDraft] = useState<string | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const field = useRef<HTMLTextAreaElement>(null)
  const editing = draft !== null
  const overLimit = editing && codePointLength(draft) > CHAT_TEXT_MAX_CHARS
  const trimmed = draft?.trim()

  useLayoutEffect(() => {
    if (editing) field.current?.focus()
  }, [editing])

  function cancel() {
    setDraft(null)
    trigger.current?.focus()
  }

  return <>
    <Button size="small" variant="text" aria-label="Edit prompt" aria-expanded={editing}
      ref={trigger} disabled={blocked && !editing} onClick={() => editing ? cancel() : setDraft(text)}>
      Edit
    </Button>
    {editing && <div className="message-actions__editor" onKeyDown={event => {
      if (event.key !== 'Escape' || event.nativeEvent.isComposing) return
      event.stopPropagation()
      event.preventDefault()
      cancel()
    }}>
      <textarea aria-label="Edited prompt" ref={field} rows={3} value={draft} aria-invalid={overLimit}
        onChange={event => setDraft(event.currentTarget.value)} />
      {overLimit && <span className="message-actions__error">Shorten your prompt to {CHAT_TEXT_MAX_CHARS} characters.</span>}
      <Button size="small" variant="text" onClick={cancel}>Cancel</Button>
      <Button size="small" disabled={blocked || !trimmed || trimmed === text.trim() || overLimit}
        onClick={() => {
          if (!trimmed) return
          cancel()
          onSubmit(trimmed)
        }}>Send edit</Button>
    </div>}
  </>
}

type CopyResult = { copied: true } | { copied: false; previousFocus: Element | null }

function AnswerActions({ text, onAnnounce, onSubmit, blocked }: MessageActionsProps) {
  const [result, setResult] = useState<CopyResult | null>(null)
  const field = useRef<HTMLTextAreaElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const attempt = useRef(0)

  async function copy() {
    const button = trigger.current
    if (!button) return
    const current = ++attempt.current
    const previousFocus = button.ownerDocument.activeElement
    let copied = false
    try {
      await navigator.clipboard.writeText(text)
      copied = true
    } catch { /* A denied or missing Clipboard API falls back to manual selection. */ }
    if (trigger.current !== button || current !== attempt.current) return
    if (copied && button.ownerDocument.activeElement === field.current) button.focus()
    setResult(copied ? { copied } : { copied, previousFocus })
    onAnnounce(copied ? 'Answer copied.' : 'Select the answer text and copy it.')
  }

  useLayoutEffect(() => {
    if (!field.current || !result || result.copied) return
    const { activeElement, hidden } = field.current.ownerDocument
    // Permission may settle after the reader has moved on to another control.
    if (!hidden && (activeElement === trigger.current || activeElement === result.previousFocus)) {
      field.current.focus()
      field.current.select()
    }
  }, [result])

  return <>
    <Button size="small" variant="text" aria-label="Copy answer" ref={trigger} onClick={() => void copy()}>
      {result?.copied ? 'Copied' : 'Copy'}
    </Button>
    {onSubmit && <Button size="small" variant="text" aria-label="Regenerate answer" disabled={blocked}
      onClick={() => onSubmit(text)}>Regenerate</Button>}
    {result?.copied === false && <label className="message-actions__fallback">
      Select the answer text and copy it.
      <textarea ref={field} readOnly aria-label="Answer text" rows={4} value={text}
        onFocus={event => event.currentTarget.select()} />
    </label>}
  </>
}

export function MessageActions(props: MessageActionsProps) {
  const { kind, text, blocked, onSubmit, messageKey, variants } = props
  // Even a caller updating text in place must invalidate a pending copy or
  // edit. Keep message contents out of React keys and the DOM.
  const [version, setVersion] = useState({ text, revision: 0 })
  if (text !== version.text) setVersion({ text, revision: version.revision + 1 })
  const key = `${messageKey ?? variants?.index ?? ''}:${version.revision}`
  const multiple = variants && variants.count > 1
  if (!multiple && !(kind === 'prompt' ? onSubmit : text)) return null

  return <div className="message-actions" data-kind={kind}>
    {multiple && <div className="message-actions__variants">
      <Button size="small" variant="text" aria-label={`Previous ${kind}`} icon="arrow_back"
        aria-disabled={blocked || variants.index === 0}
        onClick={() => { if (!blocked && variants.index > 0) variants.select(variants.index - 1) }} />
      <span>{variants.index + 1} / {variants.count}</span>
      <Button size="small" variant="text" aria-label={`Next ${kind}`} icon="arrow_forward"
        aria-disabled={blocked || variants.index === variants.count - 1}
        onClick={() => { if (!blocked && variants.index < variants.count - 1) variants.select(variants.index + 1) }} />
    </div>}
    {/* Only the message-specific state resets on a branch switch. Keep keyboard
        focus on the same navigation control even at the end of the list. */}
    {kind === 'prompt' && onSubmit && <EditPrompt key={key} text={text} blocked={blocked} onSubmit={onSubmit} />}
    {kind === 'answer' && text && <AnswerActions key={key} {...props} />}
  </div>
}
