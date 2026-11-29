import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { SourceList } from '../components/SourceList'
import { Button } from '../ds/Button'
import { GameContentCard, GameContentEntry, GameContentSection } from '../ds/GameContentCard'
import { StatBlockCard } from '../ds/StatBlockCard'
import { toHooksCardProps, toLootCardProps, toNamesCardProps, toRulesCardProps, toStatBlockCardProps } from './adapters'
import type { CardContent } from './contracts'
import { LANE_COPY } from './laneState'
import { toolById } from './registry'
import './ToolCards.css'

type Kind = Exclude<CardContent['card_kind'], 'stat_block'>

type CopyFeedback = { text: string; copied: true } | {
  text: string
  copied: false
  trigger: HTMLButtonElement
  previousFocus: Element | null
}

function CopyCard({ kind, text, announce }: { kind: Kind; text: string; announce?: (message: string) => void }) {
  const [feedback, setFeedback] = useState<CopyFeedback | null>(null)
  const fallback = useRef<HTMLTextAreaElement>(null)
  const attempt = useRef(0)
  const result = feedback?.text === text ? feedback : null

  async function copy(trigger: HTMLButtonElement) {
    const current = ++attempt.current
    const previousFocus = trigger.ownerDocument.activeElement
    let copied = false
    try {
      await navigator.clipboard.writeText(text)
      copied = true
    } catch {
      // A browser without clipboard access still lets the GM select the text.
    }
    if (!trigger.isConnected || current !== attempt.current) return
    if (copied) {
      if (trigger.ownerDocument.activeElement === fallback.current) trigger.focus()
      setFeedback({ text, copied: true })
    } else {
      setFeedback({ text, copied: false, trigger, previousFocus })
    }
    announce?.(copied ? 'Card copied.' : 'Select the card text and copy it.')
  }

  useLayoutEffect(() => {
    const field = fallback.current
    if (result?.copied !== false || !field) return
    const { activeElement, hidden } = field.ownerDocument
    if (!hidden && (activeElement === result.trigger || activeElement === result.previousFocus)) {
      field.focus()
      field.select()
    }
  }, [result])

  return <div className="tool-card__copy">
    <Button variant="text" size="small" aria-label={`Copy ${kind} card`}
      onClick={event => void copy(event.currentTarget)}>Copy</Button>
    <div className="tool-card__copy-feedback" role={announce ? undefined : 'status'}>
      {result && (result.copied ? 'Card copied.' : 'Select the card text and copy it.')}
    </div>
    {result?.copied === false && <textarea className="tool-card__copy-text aether-focus-ring"
      ref={fallback} readOnly aria-label="Card text" rows={4} value={text}
      onFocus={event => event.currentTarget.select()} />}
  </div>
}

type CopyAnnouncement = { announce?: (message: string) => void }

function Frame({ kind, title, copyBody, children, announce }: {
  kind: Kind; title: string; copyBody: string; children: ReactNode
} & CopyAnnouncement) {
  const tool = toolById(kind)
  return (
    <div className="tool-card" role="group" aria-label={tool?.label}>
      <GameContentCard kind={kind} title={title} kindLabel={tool?.label} icon={tool?.icon}
        accent="var(--md-sys-color-primary)" density="compact">
        <GameContentSection first density="compact">
          {children}
          <CopyCard kind={kind} text={`${title}\n\n${copyBody}`} announce={announce} />
        </GameContentSection>
      </GameContentCard>
    </div>
  )
}

function LootCard({ title, items, announce }: ReturnType<typeof toLootCardProps> & CopyAnnouncement) {
  const lines = items.map(({ name, quantity, value, note }) => {
    const label = quantity === undefined ? name : `${name} ×${quantity}`
    const detail = value === undefined ? label : `${label} · ${value}`
    return note === undefined ? detail : `${detail}\n${note}`
  })
  return <Frame kind="loot" title={title} copyBody={lines.join('\n\n')} announce={announce}>
    <ul className="tool-card__list">
      {items.map(({ name, quantity, value, note }, index) => (
        <li key={index}>
          <strong>{name}</strong>
          {quantity !== undefined && <> ×{quantity}</>}
          {value !== undefined && <> · {value}</>}
          {note !== undefined && <div className="tool-card__prose">{note}</div>}
        </li>
      ))}
    </ul>
  </Frame>
}

function NamesCard({ title, entries, announce }: ReturnType<typeof toNamesCardProps> & CopyAnnouncement) {
  const lines = entries.map(({ name, note }) => note === undefined ? name : `${name} · ${note}`)
  return <Frame kind="names" title={title} copyBody={lines.join('\n')} announce={announce}>
    <ul className="tool-card__list">
      {entries.map(({ name, note }, index) => (
        <li key={index}><strong>{name}</strong>{note !== undefined && <> · {note}</>}</li>
      ))}
    </ul>
  </Frame>
}

function HooksCard({ title, entries, announce }: ReturnType<typeof toHooksCardProps> & CopyAnnouncement) {
  const lines = entries.map(({ name, text }, index) => `${index + 1}. ${name}\n${text}`)
  return <Frame kind="hooks" title={title} copyBody={lines.join('\n\n')} announce={announce}>
    <ol className="tool-card__list">
      {entries.map(({ name, text }, index) => (
        <li key={index}><GameContentEntry name={name}><span className="tool-card__prose">{text}</span></GameContentEntry></li>
      ))}
    </ol>
  </Frame>
}

function RulesCard({ title, answer, sources, numbers, announce }: ReturnType<typeof toRulesCardProps> & CopyAnnouncement) {
  const references = sources.map((source, index) => {
    const heading = source.entity ?? source.section ?? source.chapter
    const book = heading && heading !== source.book ? `${heading} — ${source.book}` : source.book
    const page = source.page == null ? '' : `, p.${source.page}`
    return `[${numbers[index]}] ${book}${page}`
  })
  return <Frame kind="rules" title={title} copyBody={[answer, references.join('\n')].join('\n\n')} announce={announce}>
    <p className="tool-card__prose">{answer}</p>
    <SourceList sources={sources} numbers={numbers} />
  </Frame>
}

export function ToolCardBody({ card, announce }: { card: CardContent } & CopyAnnouncement) {
  switch (card.card_kind) {
    case 'stat_block':
      return <div className="tool-card"><StatBlockCard density="compact" {...toStatBlockCardProps(card.stat_block)} /></div>
    case 'loot':
      return <LootCard {...toLootCardProps(card.loot)} announce={announce} />
    case 'names':
      return <NamesCard {...toNamesCardProps(card.names)} announce={announce} />
    case 'hooks':
      return <HooksCard {...toHooksCardProps(card.hooks)} announce={announce} />
    case 'rules':
      return <RulesCard {...toRulesCardProps(card.rules)} announce={announce} />
    default:
      void (card satisfies never)
      return <p className="assistant-lane__placeholder">{LANE_COPY.unsupportedResult}</p>
  }
}
