import { REVEAL_COPY } from '../gm/revealCopy'
import { useCuePlayback } from './cuePlayback'
import { focusDialog } from './focusTrap'
import { useReveals } from './revealContext'
import { STOP_ALL } from './revealStop'
import './DialogTableStop.css'

function watchStopFocus(button: HTMLButtonElement | null) {
  if (!button) return
  return () => {
    const doc = button.ownerDocument
    if (doc.activeElement !== button) return
    const dialog = button.closest<HTMLElement>('[role="dialog"]')
    // The same update can close the drawer or give focus to a different modal.
    queueMicrotask(() => {
      if (!button.isConnected && doc.activeElement === doc.body && dialog?.isConnected
        && dialog.matches('[role="dialog"][aria-modal="true"]') && !dialog.closest('[hidden], [inert], [aria-hidden="true"]')) {
        focusDialog(dialog)
      }
    })
  }
}

/** A modal owns its keyboard and accessibility tree. Keep Stop reachable inside it. */
export function DialogTableStop({ hasRevealStop = false, visible = false }: { hasRevealStop?: boolean; visible?: boolean }) {
  const audio = useCuePlayback()
  const reveals = useReveals()
  const sound = audio.playback && (!audio.connected || audio.pendingStops > 0 || audio.stopError !== null
    || audio.frames.some((frame) => frame.playing !== null))
  const shown = reveals.status === 'unknown' || reveals.stopping.size > 0
    || reveals.state?.slots.some((slot) => slot.live !== null)
  if (!sound && (hasRevealStop || !shown)) return null
  return <button ref={watchStopFocus} type="button" className="dialog-table-stop"
    data-visible={visible || undefined} onClick={(event) => {
    const dialog = event.currentTarget.closest<HTMLElement>('[role="dialog"]')
    if (dialog) focusDialog(dialog)
    reveals.stop(STOP_ALL, REVEAL_COPY.everything)
    void audio.playback?.stop(null)
  }}>Stop all table sharing</button>
}
