import { useInfiniteQuery } from '@tanstack/react-query'
import { useId, useState } from 'react'

import { BoardPersonOption, type BoardPerson } from '@/components/boards/board-person-option'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { boardCandidatesOptions } from '@/hooks/board-options'
import { useBoardsDisabledFallback } from '@/hooks/use-boards'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'

/** The organization's people who are not yet admins, found by a debounced search; checking one hands the person to `onToggle`. */
export function BoardCandidateList({ tenant, boardId, hidden, draft, disabled, onToggle }: {
  readonly tenant: string | null
  readonly boardId: string
  /** People shown elsewhere (the saved and the newly picked admins). */
  readonly hidden: ReadonlySet<string>
  readonly draft: ReadonlySet<string>
  readonly disabled: boolean
  readonly onToggle: (person: BoardPerson, checked: boolean) => void
}) {
  const { t } = useTranslation()
  const id = useId()
  const [search, setSearch] = useState('')
  const query = useDebouncedValue(search.trim(), 300)
  const candidates = useInfiniteQuery(boardCandidatesOptions(tenant, boardId, query, true))
  useBoardsDisabledFallback(tenant, candidates.error)
  const settled = search.trim() === query
  const people = (candidates.data?.pages ?? []).flatMap((page) => page.items)
    .filter((person) => !hidden.has(person.user_id))
  return (
    <div className="flex flex-col gap-2">
      <Label htmlFor={`${id}-search`}>{t('Search people')}</Label>
      <Input id={`${id}-search`} type="search" autoComplete="off" value={search} placeholder={t('Name or email')} onChange={(event) => setSearch(event.target.value)} />
      <fieldset disabled={disabled} className="flex min-w-0 flex-col gap-2">
        <legend className="mb-2 text-sm font-medium">{t('Add admins')}</legend>
        {people.length === 0 ? null : (
          <div className="max-h-64 overflow-y-auto rounded-xl border border-border p-3">
            {people.map((person) => (
              <BoardPersonOption
                key={person.user_id} checked={draft.has(person.user_id)} disabled={disabled}
                person={{ id: person.user_id, name: person.display_name, email: person.email }}
                onChange={(checked) => onToggle({ id: person.user_id, name: person.display_name, email: person.email }, checked)}
              />
            ))}
          </div>
        )}
        <p role="status" className="text-sm text-muted-foreground empty:hidden">
          {candidates.isPending || !settled || candidates.isFetching ? t('Loading people…') : null}
        </p>
        {candidates.isSuccess && settled && !candidates.isFetching && people.length === 0
          ? <p className="text-sm text-muted-foreground">{t(query === '' ? 'No one else to add.' : 'No matching people. Try another name or email.')}</p> : null}
        {candidates.isError ? (
          <div className="flex flex-col items-start gap-3">
            <ErrorToast error={candidates.error} message={t('Could not load people. Try again.')} />
            <Button type="button" variant="outline" disabled={candidates.isFetching} onClick={() => { void candidates.refetch() }}>{t('Retry')}</Button>
          </div>
        ) : null}
        {candidates.hasNextPage ? (
          <Button type="button" variant="outline" className="self-start" disabled={candidates.isFetching || !settled || disabled} onClick={() => { void candidates.fetchNextPage() }}>
            {t('Load more people')}
          </Button>
        ) : null}
      </fieldset>
    </div>
  )
}
