import * as React from 'react'
import { Button } from '../ds/Button'
import {
  DEFAULT_RESPONSE_PREFERENCES,
  RESPONSE_PREFERENCE_FIELDS,
  normalizeResponsePreferences,
  readResponsePreferences,
  saveResponsePreferences,
  type ResponsePreferenceField,
  type ResponsePreferences,
} from '../responsePreferences'

const fields = Object.keys(RESPONSE_PREFERENCE_FIELDS) as ResponsePreferenceField[]

export function ResponsePreferencesSection(): React.JSX.Element {
  const [preferences, setPreferences] = React.useState(readResponsePreferences)
  const [temporary, setTemporary] = React.useState(false)
  const descriptionId = React.useId()

  function update(next: Readonly<ResponsePreferences>): void {
    setPreferences(next)
    setTemporary(!saveResponsePreferences(next))
  }

  return (
    <fieldset className="profile-page__preferences" aria-describedby={descriptionId}>
      <legend className="profile-page__section-title">Response preferences</legend>
      <p id={descriptionId} className="profile-page__preferences-note">
        These choices apply to this browser. Replies follow the same rules sources and citation requirements.
      </p>
      <div className="profile-page__preference-fields">
        {fields.map((field) => (
          <label className="profile-page__preference-field" key={field}>
            <span className="profile-page__field-label">{RESPONSE_PREFERENCE_FIELDS[field].label}</span>
            <span className="profile-page__preference-input">
              <select
                className="profile-page__preference-select"
                value={preferences[field]}
                onChange={(event) => update(normalizeResponsePreferences({
                  ...preferences, [field]: event.currentTarget.value,
                }))}
              >
                {RESPONSE_PREFERENCE_FIELDS[field].options.map(({ value, label }) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </select>
            </span>
          </label>
        ))}
      </div>
      <Button
        variant="outlined"
        className="profile-page__preferences-reset"
        onClick={() => update(DEFAULT_RESPONSE_PREFERENCES)}
      >
        Reset to defaults
      </Button>
      {temporary && (
        <p className="profile-page__preferences-note" role="status">
          These choices apply until this tab reloads. Browser storage is unavailable.
        </p>
      )}
    </fieldset>
  )
}
