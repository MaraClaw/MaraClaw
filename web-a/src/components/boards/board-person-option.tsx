import { Avatar } from '@/components/ui/avatar'

export type BoardPerson = { readonly id: string; readonly name: string; readonly email: string | null; readonly avatar: string | null }

export function BoardPersonOption({ person, checked, disabled, onChange }: {
  readonly person: BoardPerson
  readonly checked: boolean
  readonly disabled: boolean
  readonly onChange: (checked: boolean) => void
}) {
  return (
    <label className="flex min-h-11 items-start gap-3 py-2 text-sm">
      <input
        type="checkbox" className="mt-0.5 size-5 shrink-0 accent-primary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
        checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)}
      />
      <Avatar name={person.name} src={person.avatar} kind="person" />
      <span className="min-w-0">
        <span className="font-medium">{person.name}</span>
        {person.email === null ? null : <span className="block text-xs text-muted-foreground">{person.email}</span>}
      </span>
    </label>
  )
}
