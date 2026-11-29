import * as React from 'react'
import { materialSymbolClass } from './iconFont'
import './IconButton.css'

export interface IconButtonProps {
  ref?: React.Ref<HTMLButtonElement>
  /** Material Symbols Rounded ligature name, e.g. "menu", "send", "casino". */
  icon: string
  variant?: 'standard' | 'filled' | 'tonal' | 'outlined'
  size?: 'small' | 'medium' | 'large'
  /** Toggle-selected state (colors the standard variant with primary). */
  selected?: boolean
  disabled?: boolean
  /** Temporarily unavailable, while staying in the focus order. */
  'aria-disabled'?: boolean
  'aria-haspopup'?: 'menu' | 'dialog'
  'aria-expanded'?: boolean
  'aria-controls'?: string
  /** Accessible label — required since the button has no text. */
  ariaLabel?: string
  onClick?: (e: React.MouseEvent<HTMLButtonElement>) => void
  style?: React.CSSProperties
  className?: string
}

export function IconButton({
  ref,
  icon,
  variant = 'standard',
  size = 'medium',
  selected = false,
  disabled = false,
  'aria-disabled': ariaDisabled,
  'aria-haspopup': ariaHasPopup,
  'aria-expanded': ariaExpanded,
  'aria-controls': ariaControls,
  ariaLabel,
  onClick,
  style,
  className,
}: IconButtonProps): React.JSX.Element {
  const classes = ['aether-icon-btn', className].filter(Boolean).join(' ')

  return (
    <button
      ref={ref}
      type="button"
      aria-label={ariaLabel}
      aria-pressed={ariaHasPopup ? undefined : selected}
      aria-disabled={ariaDisabled}
      aria-haspopup={ariaHasPopup}
      aria-expanded={ariaExpanded}
      aria-controls={ariaControls}
      disabled={disabled}
      onClick={ariaDisabled ? undefined : onClick}
      data-variant={variant}
      data-size={size}
      data-touch-target="true"
      className={classes}
      style={style}
    >
      {/* State layer for hover/press ripple */}
      <span className="aether-icon-btn__state" aria-hidden="true" />

      <span className={materialSymbolClass(icon)} aria-hidden="true">
        {icon}
      </span>
    </button>
  )
}
