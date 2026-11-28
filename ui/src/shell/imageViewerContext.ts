import { createContext, type Dispatch, type SetStateAction } from 'react'

/** The portal registers the element that owns keyboard focus while its shell stays mounted. */
export const ImageViewerContext = createContext<Dispatch<SetStateAction<HTMLElement | null>> | null>(null)

/** A delayed shell dialog, e.g. a draft loss guard, takes precedence over the image. */
export const ImageViewerSupersededContext = createContext(false)
