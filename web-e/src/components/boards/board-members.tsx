import { useEffect, useRef, useState } from 'react'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { removeBoardMemberOptions } from '@/hooks/board-options'
import { useInfiniteQuery, useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardOut } from '@/lib/boards-api'
import { boardFailureMessage } from '@/lib/boards-messages'
import { boardMembersOptions, canRemoveMember, distinctPeople } from '@/lib/boards-query'

/** The people on a board, each with their role; admins who may remove someone confirm it on the row. */
export function BoardMembers({ board }: { readonly board: BoardOut }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { user } = useAuth()
  const tenant = user?.tenant_id ?? null
  const members = useInfiniteQuery(boardMembersOptions(tenant, board.id))
  const remove = useMutation(removeBoardMemberOptions(scope.client, tenant, board.id))
  const [confirming, setConfirming] = useState<string | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
  const [announcement, setAnnouncement] = useState('')
  const heading = useRef<HTMLHeadingElement>(null)
  const confirmation = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLUListElement>(null)
  const restoreFocus = useRef<string | null>(null)
  const people = distinctPeople(members.data?.pages)

  // A confirmation takes focus when it opens; cancelling it returns focus to the row's Remove button.
  useEffect(() => {
    if (confirming !== null) { confirmation.current?.focus(); return }
    const id = restoreFocus.current
    restoreFocus.current = null
    if (id !== null) list.current?.querySelector<HTMLButtonElement>(`[data-remove="${id}"]`)?.focus()
  }, [confirming])

  function cancel(userId: string) {
    restoreFocus.current = userId
    setProblem(null)
    setConfirming(null)
  }

  function confirmRemoval(userId: string, name: string) {
    setProblem(null)
    remove.mutate(userId, {
      onSuccess() {
        setConfirming(null)
        setAnnouncement(translate('Removed {name} from the board.', { name }))
        // The row is gone, so focus moves to the list's heading.
        heading.current?.focus()
      },
      onError(error) { setProblem(boardFailureMessage(error, 'remove-member', translate)) },
    })
  }

  return (
    <section className="space-y-3">
      <h3 ref={heading} tabIndex={-1} className="text-sm font-medium outline-none focus-visible:ring-2 focus-visible:ring-ring">{translate('People on this board')}</h3>
      <p role="status" className="sr-only">{announcement}</p>
      {members.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{translate('Loading people…')}</p>
      ) : members.isError && people.length === 0 ? (
        <BoardRequestFailure error={members.error} action="load" retrying={members.isFetching} onRetry={() => { void members.refetch() }} />
      ) : (
        <>
          <ul ref={list} className="space-y-2">
            {people.map((person) => {
              const label = person.display_name
              return (
                <li key={person.user_id} className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 rounded-xl border border-border px-3 py-2">
                  <div className="flex min-w-0 flex-1 basis-40 items-center gap-2">
                    <Avatar name={label} src={person.avatar_url} kind="person" />
                    <div className="min-w-0">
                      <p className="wrap-break-word text-sm font-medium text-foreground">{label}</p>
                      {person.email ? <p className="wrap-anywhere text-xs text-muted-foreground">{person.email}</p> : null}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {person.is_active ? null : <Badge variant="secondary">{translate('Inactive')}</Badge>}
                    <Badge variant={person.role === 'admin' ? 'soft' : 'secondary'}>
                      {person.role === 'admin' ? translate('Board admin') : translate('Member')}
                    </Badge>
                    {confirming !== person.user_id && canRemoveMember(board.role, person.role) ? (
                      <Button
                        variant="outline" size="sm" className="h-11" data-remove={person.user_id}
                        aria-label={translate('Remove {name} from this board', { name: label })}
                        onClick={() => { setProblem(null); setConfirming(person.user_id) }}
                      >{translate('Remove')}</Button>
                    ) : null}
                  </div>
                  {confirming === person.user_id ? (
                    <div
                      ref={confirmation} tabIndex={-1} role="group" aria-label={translate('Remove {name} from this board?', { name: label })}
                      {...escapeCancelsMark} onKeyDown={(event) => cancelOnEscape(event, () => cancel(person.user_id))}
                      className="flex basis-full flex-wrap items-center gap-2 rounded-lg bg-muted/60 p-3 outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      <p className="min-w-0 flex-1 basis-48 wrap-break-word text-sm">{translate('Remove {name} from this board?', { name: label })}</p>
                      <Button
                        variant="outline" size="sm" className="h-11 border-destructive/40 text-destructive hover:bg-destructive/10 hover:text-destructive"
                        disabled={remove.isPending} onClick={() => confirmRemoval(person.user_id, label)}
                      >{translate('Remove')}</Button>
                      <Button variant="ghost" size="sm" className="h-11" disabled={remove.isPending} onClick={() => cancel(person.user_id)}>{translate('Cancel')}</Button>
                    </div>
                  ) : null}
                </li>
              )
            })}
          </ul>
          {problem ? <p role="alert" className="text-sm text-destructive">{problem}</p> : null}
          {members.isError ? <BoardRequestFailure error={members.error} action="load" /> : null}
          {members.hasNextPage ? (
            <Button variant="outline" className="h-11" disabled={members.isFetching} onClick={() => { void members.fetchNextPage() }}>{translate('Load more')}</Button>
          ) : null}
        </>
      )}
    </section>
  )
}
