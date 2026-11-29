/**
 * Signed-in Profile. The account supplies the role. The display name,
 * avatar color, and response preferences are saved in the browser.
 */

import * as React from 'react'
import { Avatar, type AvatarTone } from '../ds/Avatar'
import { Card } from '../ds/Card'
import { TextField } from '../ds/TextField'
import { Switch } from '../ds/Switch'
import { Button } from '../ds/Button'
import { useCurrentUser } from './currentUser'
import { useAppNav } from './AppNav'
import { GoogleOutcomeNotice } from './GoogleOutcomeNotice'
import { ProfileGoogleSection } from './ProfileGoogleSection'
import { ResponsePreferencesSection } from './ResponsePreferencesSection'
import './ProfilePage.css'

const TONE_OPTIONS: readonly { tone: AvatarTone; label: string }[] = [
  { tone: 'gold', label: 'Gold' },
  { tone: 'ember', label: 'Ember' },
  { tone: 'verdigris', label: 'Verdigris' },
  { tone: 'arcane', label: 'Arcane' },
]

export function ProfilePage(): React.JSX.Element {
  const { user, setDisplayName, setAvatarTone } = useCurrentUser()
  const { backToWorkspace } = useAppNav()
  const tone = user.avatarTone ?? 'gold'

  return (
    <div className="profile-page">
      <Card className="profile-page__card">
        <header className="profile-page__header">
          <Avatar name={user.displayName} tone={tone} size={72} />
          <h1 className="profile-page__title">Profile</h1>
        </header>

        <TextField
          label="Display name"
          value={user.displayName}
          onChange={(e) => setDisplayName(e.target.value)}
          fullWidth
        />

        <fieldset className="profile-page__tones">
          <legend className="profile-page__legend">Avatar color</legend>
          <div className="profile-page__tone-row">
            {TONE_OPTIONS.map(({ tone: t, label }) => (
              <button
                key={t}
                type="button"
                className={
                  t === tone
                    ? 'profile-page__tone profile-page__tone--selected'
                    : 'profile-page__tone'
                }
                aria-pressed={t === tone}
                aria-label={`${label} avatar`}
                onClick={() => setAvatarTone(t)}
              >
                <Avatar name={user.displayName} tone={t} size={40} />
              </button>
            ))}
          </div>
        </fieldset>
        <p className="profile-page__local-note">Your display name and avatar are saved in this browser.</p>

        <div className="profile-page__role">
          <span id="profile-role-label">Dungeon Master</span>
          {/* Read-only (x5bz.2): fixed by the invite that created this
              account; the server enforces it on the GM channel. */}
          <Switch
            checked={user.role === 'dm'}
            disabled
            ariaLabel="Dungeon Master role"
          />
        </div>

        <ResponsePreferencesSection />

        <GoogleOutcomeNotice scope="profile" />
        <ProfileGoogleSection />

        <Button
          variant="filled"
          icon="arrow_back"
          onClick={backToWorkspace}
          className="profile-page__back"
        >
          Back to chat
        </Button>
      </Card>
    </div>
  )
}
