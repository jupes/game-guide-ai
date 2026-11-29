import { PRIVATE_DOCUMENT_WARNING } from './documentExport'
import printStyles from './printDocumentCopy.css?inline'

/** The supplied node is the rendered export artifact. The workspace is never copied into the print document. */
export function printDocumentCopy(markdown: HTMLElement, gmOnly: boolean): boolean {
  const printWindow = window.open('', '_blank')
  if (printWindow === null) return false

  try {
    printWindow.opener = null
    const target = printWindow.document
    target.documentElement.lang = document.documentElement.lang || 'en'
    const viewport = target.createElement('meta')
    viewport.name = 'viewport'
    viewport.content = 'width=device-width, initial-scale=1'
    const style = target.createElement('style')
    style.textContent = printStyles
    target.head.replaceChildren(viewport, style)
    target.title = markdown.querySelector('h1')?.textContent || 'Document'

    const copy = target.importNode(markdown, true)
    const content = target.createElement('main')
    content.append(copy)
    const controls = target.createElement('div')
    controls.className = 'print-controls'
    const print = target.createElement('button')
    print.className = 'print-action'
    print.type = 'button'
    print.textContent = 'Print'
    print.addEventListener('click', () => printWindow.print())
    controls.append(print)
    target.body.replaceChildren(controls)

    if (gmOnly) {
      // The on-screen warning is already in the artifact. A repeating table header
      // carries it on each paper page, including pages containing only part of a field.
      const first = copy.firstElementChild
      if (first?.matches('p') && first.textContent === PRIVATE_DOCUMENT_WARNING) first.remove()
      const pages = target.createElement('table')
      pages.setAttribute('role', 'presentation')
      pages.createTHead().insertRow().insertCell().textContent = PRIVATE_DOCUMENT_WARNING
      pages.createTBody().insertRow().insertCell().append(content)
      target.body.append(pages)
    } else {
      target.body.append(content)
    }
  } catch {
    printWindow.close()
    return false
  }

  // The dedicated view remains available when a browser declines the automatic
  // request. Its own Print button invokes the same document with a local gesture.
  try {
    printWindow.print()
  } catch {
    // The view's Print control remains usable.
  }
  return true
}
