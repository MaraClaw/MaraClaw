/** The letters shown in place of a photo: the first letter of the first and last word, or the first two of a single word. */
export function personInitials(name: string): string {
  const words = name.trim().split(/\s+/u).filter((word) => word !== '')
  const first = words[0]
  const last = words.at(-1)
  if (first === undefined || last === undefined) return '?'
  const letters = words.length === 1 ? [...first].slice(0, 2) : [...first].slice(0, 1).concat([...last].slice(0, 1))
  return letters.join('').toLocaleUpperCase()
}
