/**
 * ProfilePage (swe1.7) — render + edit + navigation.
 *
 * Driven through a stateful harness so name/tone edits flow through the real
 * setters and the avatar re-derives. Role (x5bz.2) is server-set and passed
 * in as a fixed prop — no longer mutable from this screen.
 */

import { afterEach, describe, it, expect, vi } from 'vitest'
import { useState } from 'react'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AppNavContext } from './AppNav'
import type { AppNavState, ChatMode } from './AppNav'
import { CurrentUserContext } from './currentUser'
import type { CurrentUserContextValue, UserRole } from './currentUser'
import { deriveInitials, type AvatarTone } from '../ds/Avatar'
import {
  DEFAULT_RESPONSE_PREFERENCES,
  RESPONSE_PREFERENCES_KEY,
  clearTemporaryResponsePreferences,
  preferredStatBlockDensity,
  readResponsePreferences,
} from '../responsePreferences'
import { ProfilePage } from './ProfilePage'

interface HarnessProps {
  role?: UserRole
  mode?: ChatMode
  setMode?: (m: ChatMode) => void
  backToWorkspace?: () => void
}

/** ProfilePage wired to real name/tone state + spyable nav actions. Role is
 * fixed for the render (server-authoritative as of x5bz.2). */
function Harness({
  role = 'player',
  mode = 'sage',
  setMode = vi.fn(),
  backToWorkspace = vi.fn(),
}: HarnessProps) {
  const [displayName, setDisplayName] = useState('Adventurer')
  const [avatarTone, setAvatarTone] = useState<AvatarTone>('gold')

  const userValue: CurrentUserContextValue = {
    user: {
      id: 'guest',
      displayName,
      initials: deriveInitials(displayName),
      avatarTone,
      role,
      signOut: vi.fn(),
      editProfile: vi.fn(),
    },
    authStatus: 'authenticated',
    retryAuthCheck: vi.fn(),
    signIn: vi.fn(),
    setDisplayName,
    setAvatarTone,
  }

  const navValue: AppNavState = {
    screen: 'profile',
    mode,
    conversationId: null,
    enterWorkspace: vi.fn(),
    setMode,
    setConversationId: vi.fn(),
    backToLanding: vi.fn(),
    openProfile: vi.fn(),
    backToWorkspace,
  }

  return (
    <AppNavContext.Provider value={navValue}>
      <CurrentUserContext.Provider value={userValue}>
        <ProfilePage />
      </CurrentUserContext.Provider>
    </AppNavContext.Provider>
  )
}

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.removeItem(RESPONSE_PREFERENCES_KEY)
  clearTemporaryResponsePreferences()
})

describe('ProfilePage (swe1.7)', () => {
  it('shows the current name, avatar, and role', () => {
    render(<Harness />)
    expect(screen.getByRole('heading', { name: 'Profile' })).toBeInTheDocument()
    expect(screen.getByRole('textbox')).toHaveValue('Adventurer')
    // Not a DM by default → role switch is off.
    expect(screen.getByRole('switch', { name: /dungeon master/i })).not.toBeChecked()
    // Avatars render the derived initials ('Adventurer' → 'A').
    expect(screen.getAllByText('A').length).toBeGreaterThan(0)
  })

  it('labels and saves browser response preferences, then resets every choice', async () => {
    const user = userEvent.setup()
    const profile = render(<Harness />)
    const section = within(screen.getByRole('group', { name: 'Response preferences' }))
    const length = section.getByRole('combobox', { name: 'Answer length' })
    const citations = section.getByRole('combobox', { name: 'Citation placement' })
    length.focus()
    await user.tab()
    expect(citations).toHaveFocus()
    await user.selectOptions(length, 'concise')
    await user.selectOptions(citations, 'citation_forward')
    await user.selectOptions(section.getByRole('combobox', { name: 'Stat block layout' }), 'expanded')
    await user.selectOptions(section.getByRole('combobox', { name: 'Tone' }), 'warm')
    expect(readResponsePreferences()).toEqual({
      verbosity: 'concise', rules_citations: 'citation_forward', stat_block_format: 'expanded', tone: 'warm',
    })
    expect(preferredStatBlockDensity('compact')).toBe('default')
    profile.unmount()

    render(<Harness />)
    expect(screen.getByRole('combobox', { name: 'Answer length' })).toHaveValue('concise')
    expect(screen.getByRole('combobox', { name: 'Tone' })).toHaveValue('warm')
    await user.click(screen.getByRole('button', { name: 'Reset to defaults' }))
    for (const control of screen.getAllByRole('combobox')) expect(control).toHaveValue('default')
    expect(readResponsePreferences()).toEqual(DEFAULT_RESPONSE_PREFERENCES)
    expect(preferredStatBlockDensity('compact')).toBe('compact')
  })

  it('keeps a choice for chat when browser storage cannot save it', async () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('Blocked') })
    const user = userEvent.setup()
    render(<Harness />)
    await user.selectOptions(screen.getByRole('combobox', { name: 'Tone' }), 'dramatic')
    expect(screen.getByRole('status')).toHaveTextContent('until this tab reloads')
    expect(readResponsePreferences().tone).toBe('dramatic')
  })

  it('editing the name updates it and the avatar re-derives its initials', async () => {
    render(<Harness />)
    const input = screen.getByRole('textbox')
    await userEvent.clear(input)
    await userEvent.type(input, 'Astra Vail')
    expect(input).toHaveValue('Astra Vail')
    // Initials update: 'Astra Vail' → 'AV' (absent before the rename).
    expect(screen.getAllByText('AV').length).toBeGreaterThan(0)
  })

  it('choosing an avatar tone selects it', async () => {
    render(<Harness />)
    const arcane = screen.getByRole('button', { name: /arcane avatar/i })
    expect(arcane).toHaveAttribute('aria-pressed', 'false')
    await userEvent.click(arcane)
    expect(arcane).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /gold avatar/i })).toHaveAttribute('aria-pressed', 'false')
  })

  // x5bz.2: role is server-authoritative (fixed by the invite) — the switch
  // just displays it, and can no longer be toggled from this screen.
  it('shows the DM role as read-only and disabled', () => {
    render(<Harness role="dm" />)
    const roleSwitch = screen.getByRole('switch', { name: /dungeon master/i })
    expect(roleSwitch).toBeChecked()
    expect(roleSwitch).toBeDisabled()
  })

  it('Back to chat returns to the workspace', async () => {
    const backToWorkspace = vi.fn()
    render(<Harness backToWorkspace={backToWorkspace} />)
    await userEvent.click(screen.getByRole('button', { name: /back to chat/i }))
    expect(backToWorkspace).toHaveBeenCalledTimes(1)
  })

  it('explains browser-local profile settings on the signed-in page', () => {
    render(<Harness />)
    expect(screen.getByText('Your display name and avatar are saved in this browser.')).toBeVisible()
    expect(screen.queryByText('Available once you have an account')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Back to chat' })).toBeVisible()
  })
})
