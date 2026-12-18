/** The saved departments after one checkbox changed; a saved department that is not among the visible choices stays. */
export function toggleDepartment(selected: readonly string[], departmentId: string, checked: boolean) {
  if (!checked) return selected.filter((id) => id !== departmentId)
  return selected.includes(departmentId) ? selected : [...selected, departmentId]
}

/** How many saved departments the visible choices do not show. */
export function outsideChoices(selected: readonly string[], choices: readonly { readonly id: string }[]) {
  const visible = new Set(choices.map((choice) => choice.id))
  return selected.filter((id) => !visible.has(id)).length
}
