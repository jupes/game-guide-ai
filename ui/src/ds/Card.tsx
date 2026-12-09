/**
 * Card — Material 3 card surface — warm paper with umber shadow.
 *
 * Behavior #6:
 *  - Variants: elevated (default), filled, outlined
 *  - `interactive` adds hover elevation lift + state layer
 *  - 16px radius via --aether-radius-card token
 *  - 24px default padding via --aether-card-padding token
 *  - onClick makes the whole surface a keyboard-accessible action
 */

import React from 'react'
import './Card.css'

export interface CardProps extends React.HTMLAttributes<HTMLDivElement> {
  variant?: 'elevated' | 'filled' | 'outlined'
  /** Adds hover elevation + state layer; pair with onClick. */
  interactive?: boolean
  /** Apply default 24px padding. @default true */
  padded?: boolean
}

export function Card({
  children,
  variant = 'elevated',
  interactive = false,
  onClick,
  role = onClick ? 'button' : undefined,
  tabIndex = onClick ? 0 : undefined,
  onKeyDown,
  onKeyUp,
  onBlur,
  padded = true,
  style,
  className = '',
  ...rest
}: CardProps) {
  // Cards may hold headings and paragraphs. Keep the div and its click event
  // contract, and leave custom roles and their keyboard patterns to the caller.
  const button = onClick && role === 'button'
  const disabled = rest['aria-disabled'] === true || rest['aria-disabled'] === 'true'
  const spaceDown = React.useRef(false)

  function handleKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    onKeyDown?.(event)
    if (event.defaultPrevented || event.target !== event.currentTarget || event.nativeEvent.isComposing) return
    if (event.key === 'Enter') {
      event.preventDefault()
      if (!disabled) event.currentTarget.click()
    } else if (event.key === ' ') {
      // Like a native button, prevent scrolling on press and activate on release.
      event.preventDefault()
      if (!event.repeat) spaceDown.current = !disabled
    }
  }

  function handleKeyUp(event: React.KeyboardEvent<HTMLDivElement>) {
    onKeyUp?.(event)
    if (event.key !== ' ' || !spaceDown.current) return
    spaceDown.current = false
    if (!disabled && !event.defaultPrevented && event.target === event.currentTarget) event.currentTarget.click()
  }

  const classes = [
    'card',
    `card--${variant}`,
    padded ? 'card--padded' : '',
    interactive ? 'card--interactive' : '',
    className,
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <div
      className={classes}
      role={role}
      tabIndex={tabIndex}
      data-touch-target={onClick ? 'true' : undefined}
      onClick={disabled ? undefined : onClick}
      onKeyDown={button ? handleKeyDown : onKeyDown}
      onKeyUp={button ? handleKeyUp : onKeyUp}
      onBlur={event => {
        spaceDown.current = false
        onBlur?.(event)
      }}
      style={style}
      {...rest}
    >
      {interactive && <span className="card__state-layer" aria-hidden="true" />}
      {children}
    </div>
  )
}
