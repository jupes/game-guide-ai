/**
 * AppHeader — persistent channel switcher band (swe1.4).
 *
 * Sits under the TopBar so switching channels no longer depends on the LeftNav.
 * Renders the role-gated channels as accented filter chips using the shared switch,
 * with the shared theme control anchored at the right edge.
 *
 * On the narrow layout (agent-forge-harness-0rn) WorkspaceShell passes
 * `showSettings={false}`: ModelPicker and the theme control move into the
 * LeftNav drawer, and the band keeps only the channels, so a phone's header
 * is one row.
 *
 * The workspace reveal indicator (agent-forge-harness-1kg.7.3 PR-2, REVEAL-14) shares this
 * row, so it is on screen in every channel. It must stay operable above any modal, so the
 * shell cannot make the whole band `inert`: it passes `inert` here instead, and the band
 * makes inert everything but the indicator.
 */

import * as React from 'react'
import { Chip } from '../ds/Chip'
import { Switch } from '../ds/Switch'
import { useTheme } from '../ds/theme'
import { useAppNav } from './AppNav'
import { useChannelSwitch } from './channelSwitch'
import { useCurrentUser } from './currentUser'
import { focusDialog } from './focusTrap'
import { ModelPicker } from './ModelPicker'
import { modesForRole, accentClass } from './modes'
import { RevealIndicator } from './RevealIndicator'
import { LiveCueControls } from './cuePlayback'
import './AppHeader.css'
import './modeAccents.css'

export interface AppHeaderProps {
  /** false on the narrow layout: ModelPicker and the theme control move to
   * the drawer. @default true */
  showSettings?: boolean
  /** A modal is open: everything in the band but the reveal indicator is inert. @default false */
  inert?: boolean
  compactLive?: boolean
  imageViewer?: HTMLElement | null
  tableStopInDialog?: boolean
}

interface HeaderLiveProps {
  compactLive: boolean
  modalOpen: boolean
  imageViewer: HTMLElement | null
  tableStopInDialog: boolean
  fallbackFocus: () => void
}

// LAYOUT-6: take the actual focus snapshot before React removes a split or combined control.
// Remembering the last focus event would also move focus after a user had deliberately blurred it.
class HeaderLiveControls extends React.Component<HeaderLiveProps, object, Element | null> {
  private readonly group = React.createRef<HTMLDivElement>()
  private replacingFocus = false

  getSnapshotBeforeUpdate(previous: HeaderLiveProps): Element | null {
    if (previous.compactLive === this.props.compactLive || previous.imageViewer || this.props.imageViewer) return null
    const active = this.group.current?.ownerDocument.activeElement ?? null
    this.replacingFocus = active !== null && this.group.current?.contains(active) === true
    return this.replacingFocus ? active : null
  }

  componentDidUpdate(_previous: HeaderLiveProps, _state: object, before: Element | null): void {
    this.replacingFocus = false
    if (before) this.restoreRemovedFocus(before)
  }

  private restoreRemovedFocus(before: Element, namedSurface?: HTMLElement | null): void {
    const document = this.group.current?.ownerDocument
    if (before.isConnected || !document || document.activeElement !== document.body) return
    let replacement: HTMLElement | null | undefined
    if (namedSurface?.isConnected) {
      const summary = namedSurface.querySelector<HTMLButtonElement>('.reveal-indicator__summary')
      // An outside press dismisses the list without moving focus. A peer
      // removing one of its rows leaves that same disclosure expanded.
      if (before.closest('li') && summary?.getAttribute('aria-expanded') === 'false') return
      if (!this.props.modalOpen) replacement = summary ?? namedSurface
    } else if (!this.props.modalOpen && before.matches('.gm-audio-strip__stop-all, .reveal-indicator__stop-all')) {
      replacement = this.group.current?.querySelector<HTMLButtonElement>(
        this.props.compactLive || before.matches('.gm-audio-strip__stop-all')
          ? '.reveal-indicator__stop-all' : '.gm-audio-strip__stop-all',
      )
    }
    if (replacement) {
      replacement.focus({ preventScroll: true })
      if (document.activeElement === replacement) return
    }
    this.props.fallbackFocus()
  }

  private handleControlRemoval = (namedSurface?: HTMLElement | null): void => {
    if (this.replacingFocus) return
    const before = this.group.current?.ownerDocument.activeElement
    // Either read can settle after the layout switch. Choose the surviving
    // control after React has finished committing both sibling updates.
    if (before) queueMicrotask(() => this.restoreRemovedFocus(before, namedSurface))
  }

  private watchRemoval(node: HTMLElement | null, namedSurface?: HTMLElement | null) {
    if (node) return () => {
      if (node.contains(node.ownerDocument.activeElement)) this.handleControlRemoval(namedSurface)
    }
  }

  private audioRegionRef = (node: HTMLElement | null) => this.watchRemoval(node)

  private namedItemRef = (node: HTMLElement | null) =>
    this.watchRemoval(node, node?.closest<HTMLElement>('.reveal-indicator, .gm-audio-strip'))

  render(): React.JSX.Element {
    const { compactLive, imageViewer, fallbackFocus, tableStopInDialog } = this.props
    return <div ref={this.group} className="app-header__live" inert={tableStopInDialog || undefined}
      onClick={imageViewer ? fallbackFocus : undefined}>
      <RevealIndicator namedItemRef={this.namedItemRef} fallbackFocus={this.handleControlRemoval}
        compactLive={compactLive} imageOpen={imageViewer !== null} />
      {!compactLive && !imageViewer && <LiveCueControls namedItemRef={this.namedItemRef} ref={this.audioRegionRef} />}
    </div>
  }
}

export function AppHeader({
  showSettings = true, inert = false, compactLive = false, imageViewer = null, tableStopInDialog = false,
}: AppHeaderProps): React.JSX.Element {
  const { mode } = useAppNav()
  const switchChannel = useChannelSwitch()
  const { user } = useCurrentUser()
  const { theme, toggleTheme } = useTheme()
  const channelsRef = React.useRef<HTMLDivElement>(null)
  React.useLayoutEffect(() => {
    const strip = channelsRef.current
    const selected = strip?.querySelector<HTMLElement>('[aria-pressed="true"]')
    if (!strip || !selected) return

    // A channel can change from the drawer or a deep link without giving its
    // header chip focus. Scroll only this strip so the workspace stays put.
    const showSelected = () => {
      if (strip.scrollWidth <= strip.clientWidth) return
      const { left, right } = strip.getBoundingClientRect()
      const chip = selected.getBoundingClientRect()
      if (chip.left < left) strip.scrollLeft += Math.floor(chip.left - left)
      else if (chip.right > right) strip.scrollLeft += Math.ceil(chip.right - right)
    }
    showSelected()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(showSelected)
    observer.observe(strip)
    // Font loading and chip widths can shift the selected chip within the strip.
    for (const chip of strip.children) observer.observe(chip)
    return () => observer.disconnect()
  }, [mode, user.role])

  // A header Stop can be tapped above the image, but its keyboard stays in the viewer, including
  // after an unacknowledged Stop. In the normal workspace the selected channel is the fallback.
  const afterLiveControl = React.useCallback((): void => {
    if (imageViewer) {
      if (imageViewer.isConnected && !imageViewer.contains(document.activeElement)) imageViewer.focus({ preventScroll: true })
      return
    }
    if (inert) {
      // Several workspace dialogs use a body portal. The modal owns keyboard
      // focus while the selected channel and its siblings are inert.
      const dialog = channelsRef.current?.ownerDocument.querySelector<HTMLElement>(
        '[role="dialog"][aria-modal="true"]:not([hidden], [hidden] *, [inert], [inert] *)',
      )
      if (dialog) focusDialog(dialog)
      return
    }
    channelsRef.current?.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus()
  }, [imageViewer, inert])

  return (
    <nav className="app-header" aria-label="Channels">
      <div className="app-header__controls" inert={inert}>
        <div ref={channelsRef} className="app-header__channels">
          {modesForRole(user.role).map(({ mode: m, icon, label }) => (
            <Chip
              key={m}
              type="filter"
              icon={icon}
              label={label}
              selected={mode === m}
              onClick={() => switchChannel(m)}
              className={`app-header__channel ${accentClass(m)}`}
            />
          ))}
        </div>
      </div>

      <HeaderLiveControls compactLive={compactLive} modalOpen={inert || imageViewer !== null} tableStopInDialog={tableStopInDialog}
        imageViewer={imageViewer} fallbackFocus={afterLiveControl} />

      {showSettings && (
        <div className="app-header__controls" inert={inert}>
          <ModelPicker />

          <div className="app-header__theme">
            <span className="app-header__theme-label">Dark theme</span>
            <Switch
              checked={theme === 'dark'}
              onChange={toggleTheme}
              ariaLabel="Dark theme"
            />
          </div>
        </div>
      )}
    </nav>
  )
}
