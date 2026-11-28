import { REVEAL_COPY } from '../gm/revealCopy'
import { useCuePlayback } from './cuePlayback'
import { useReveals } from './revealContext'
import { STOP_ALL } from './revealStop'
import './DialogTableStop.css'

/** A modal owns its keyboard and accessibility tree. Keep Stop reachable inside it. */
export function DialogTableStop({ hasRevealStop = false }: { hasRevealStop?: boolean }) {
  const audio = useCuePlayback()
  const reveals = useReveals()
  const sound = audio.playback && (!audio.connected || audio.pendingStops > 0 || audio.stopError !== null
    || audio.frames.some((frame) => frame.playing !== null))
  const shown = reveals.status === 'unknown' || reveals.stopping.size > 0
    || reveals.state?.slots.some((slot) => slot.live !== null)
  if (!sound && (hasRevealStop || !shown)) return null
  return <button type="button" className="dialog-table-stop" onClick={(event) => {
    const dialog = event.currentTarget.closest<HTMLElement>('[role="dialog"]')
    // The trap wraps Shift+Tab from the dialog itself, including after Stop disappears.
    const fallback = dialog?.hasAttribute('tabindex') ? dialog : dialog?.querySelector<HTMLElement>('h2[tabindex]')
    fallback?.focus({ preventScroll: true })
    reveals.stop(STOP_ALL, REVEAL_COPY.everything)
    void audio.playback?.stop(null)
  }}>Stop all table sharing</button>
}
