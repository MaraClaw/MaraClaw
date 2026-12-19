export const COLUMN_NAME_MAX = 100

export type ColumnNameCheck = { readonly name: string; readonly problem: null | 'empty' | 'too_long' }

/** The name a column form would send: trimmed, one to `COLUMN_NAME_MAX` characters counted as people count them (emoji are one). */
export function checkColumnName(raw: string): ColumnNameCheck {
  const name = raw.trim()
  if (name === '') return { name, problem: 'empty' }
  return { name, problem: [...name].length > COLUMN_NAME_MAX ? 'too_long' : null }
}

/**
 * Where moving a column one place goes, as the `after_id` of the move: the column it ends up behind, or null for the
 * first place. Null result: no such column, or it already sits at that end.
 */
export function columnMoveTarget<Column extends { readonly id: string }>(
  columns: readonly Column[], columnId: string, direction: 'up' | 'down',
): { readonly afterId: string | null } | null {
  const index = columns.findIndex((column) => column.id === columnId)
  if (index === -1) return null
  if (direction === 'up') return index === 0 ? null : { afterId: columns[index - 2]?.id ?? null }
  const next = columns[index + 1]
  return next === undefined ? null : { afterId: next.id }
}

/** The columns a deleted column's tickets can move to. */
export function deleteTargets<Column extends { readonly id: string }>(columns: readonly Column[], columnId: string): Column[] {
  return columns.filter((column) => column.id !== columnId)
}
