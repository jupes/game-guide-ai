import type { Page } from '@playwright/test'
import jsQR from 'jsqr'

/** Decode the exact browser pixels captured by the caller. */
export async function decodeQrScreenshot(page: Page, png: Buffer): Promise<string | undefined> {
  const raster = await page.evaluate(async base64 => {
    const bytes = Uint8Array.from(atob(base64), c => c.charCodeAt(0))
    const bitmap = await createImageBitmap(new Blob([bytes], { type: 'image/png' }))
    const canvas = document.createElement('canvas')
    canvas.width = bitmap.width
    canvas.height = bitmap.height
    const context = canvas.getContext('2d')!
    context.drawImage(bitmap, 0, 0)
    bitmap.close()
    const { data, width, height } = context.getImageData(0, 0, canvas.width, canvas.height)
    return { rgba: Array.from(data), width, height }
  }, png.toString('base64'))
  return jsQR(Uint8ClampedArray.from(raster.rgba), raster.width, raster.height)?.data
}
