import subsetNames from './tokens/aetheril-symbols.json'

const subset = new Set<string>(subsetNames)

export function materialSymbolClass(name: string): string {
  return !name || subset.has(name)
    ? 'material-symbols-rounded'
    : 'material-symbols-rounded material-symbols-rounded--full'
}
