import { useId, useRef, useState } from 'react'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { Avatar } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { addBoardMemberOptions } from '@/hooks/board-options'
import { useInfiniteQuery, useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardOut } from '@/lib/boards-api'
import { boardFailureMessage } from '@/lib/boards-messages'
import { boardCandidatesOptions, distinctPeople } from '@/lib/boards-query'

/** Search the organization's people and put them on the board; a person added leaves the results. */
export function BoardMemberCandidates({ board }: { readonly board: BoardOut }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { user } = useAuth()
  const tenant = user?.tenant_id ?? null
  const [draft, setDraft] = useState('')
  const search = useDebouncedValue(draft.trim())
  const candidates = useInfiniteQuery(boardCandidatesOptions(tenant, board.id, search, true))
  const add = useMutation(addBoardMemberOptions(scope.client, tenant, board.id))
  const [problem, setProblem] = useState<string | null>(null)
  const [announcement, setAnnouncement] = useState('')
  const input = useRef<HTMLInputElement>(null)
  const inputId = useId()
  const people = distinctPeople(candidates.data?.pages)

  function addPerson(userId: string, name: string) {
    setProblem(null)
    add.mutate(userId, {
      onSuccess() {
        setAnnouncement(translate('Added {name} to the board.', { name }))
        // The row leaves the results, so focus returns to the search box for the next person.
        input.current?.focus()
      },
      onError(error) { setProblem(boardFailureMessage(error, 'add-member', translate)) },
    })
  }

  return (
    <section className="space-y-3">
      <div className="space-y-2">
        <Label htmlFor={inputId}>{translate('Search by name or email')}</Label>
        <Input id={inputId} ref={input} type="search" autoComplete="off" value={draft} onChange={scope.effect((event) => setDraft(event.target.value))} />
      </div>
      <p role="status" className="sr-only">{announcement}</p>
      {candidates.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{translate('Loading people…')}</p>
      ) : candidates.isError && people.length === 0 ? (
        <BoardRequestFailure error={candidates.error} action="load" retrying={candidates.isFetching} onRetry={() => { void candidates.refetch() }} />
      ) : (
        <>
          {people.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {search === '' ? translate('No one is left to add.') : translate('No people match “{query}”.', { query: search })}
            </p>
          ) : (
            <ul aria-busy={candidates.isPlaceholderData} className="space-y-2">
              {people.map((person) => (
                <li key={person.user_id} className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 rounded-xl border border-border px-3 py-2">
                  <div className="flex min-w-0 flex-1 basis-40 items-center gap-2">
                    <Avatar name={person.display_name} src={person.avatar_url} kind="person" />
                    <div className="min-w-0">
                      <p className="wrap-break-word text-sm font-medium text-foreground">{person.display_name}</p>
                      {person.email ? <p className="wrap-anywhere text-xs text-muted-foreground">{person.email}</p> : null}
                    </div>
                  </div>
                  <Button
                    variant="outline" size="sm" className="h-11"
                    aria-label={translate('Add {name} to this board', { name: person.display_name })}
                    disabled={add.isPending} onClick={() => addPerson(person.user_id, person.display_name)}
                  >{translate('Add')}</Button>
                </li>
              ))}
            </ul>
          )}
          {problem ? <p role="alert" className="text-sm text-destructive">{problem}</p> : null}
          {candidates.isError ? <BoardRequestFailure error={candidates.error} action="load" /> : null}
          {candidates.hasNextPage ? (
            <Button variant="outline" className="h-11" disabled={candidates.isFetching} onClick={() => { void candidates.fetchNextPage() }}>{translate('Load more')}</Button>
          ) : null}
        </>
      )}
    </section>
  )
}
