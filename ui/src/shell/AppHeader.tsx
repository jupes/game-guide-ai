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
}

export function AppHeader({ showSettings = true, inert = false, compactLive = false, imageViewer = null }: AppHeaderProps): React.JSX.Element {
  const { mode } = useAppNav()
  const switchChannel = useChannelSwitch()
  const { user } = useCurrentUser()
  const { theme, toggleTheme } = useTheme()
  const channelsRef = React.useRef<HTMLDivElement>(null)
  // A header Stop can be tapped above the image, but its keyboard stays in the viewer, including
  // after an unacknowledged Stop. In the normal workspace the selected channel is the fallback.
  const afterLiveControl = React.useCallback((): void => {
    if (imageViewer) {
      if (imageViewer.isConnected && !imageViewer.contains(document.activeElement)) imageViewer.focus({ preventScroll: true })
      return
    }
    channelsRef.current?.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus()
  }, [imageViewer])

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

      <div className="app-header__live" onClick={imageViewer ? afterLiveControl : undefined}>
        <RevealIndicator fallbackFocus={afterLiveControl} compactLive={compactLive} imageOpen={imageViewer !== null} />
        {!compactLive && !imageViewer && <LiveCueControls />}
      </div>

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
