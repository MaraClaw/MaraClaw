import { useQuery } from '@tanstack/react-query'
import { useParams, useSearchParams } from 'react-router-dom'

import { BoardBody } from '@/components/boards/board-body'
import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardRoleBadge } from '@/components/boards/board-role-badge'
import { BoardSettings } from '@/components/boards/board-settings'
import { BoardsTurnedOff } from '@/components/boards/boards-turned-off'
import { BackLink } from '@/components/ui/back-button'
import { boardsStatusOptions } from '@/hooks/board-options'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { boardFailure } from '@/lib/boards-api'
import { boardOptions, canManageBoard } from '@/lib/boards-query'

export function BoardPage() {
  const { t } = useTranslation()
  const { boardId = '' } = useParams()
  const { user } = useAuth()
  const tenant = user?.tenant_id ?? null
  const [search, setSearch] = useSearchParams()
  // The open ticket lives in the address (`?ticket=<id>`), so a link to it opens its window; opening adds a history entry, closing replaces it.
  const ticketId = search.get('ticket') || null
  const board = useQuery(boardOptions(tenant, boardId))
  // Read from the cache only: a refusal anywhere on the board (the poll included) files "turned off" there.
  const status = useQuery(boardsStatusOptions(tenant, false))
  const back = <BackLink label={t('Back to boards')} to="/boards" />

  if (status.data?.enabled === false || boardFailure(board.error).code === 'boards_disabled') {
    return (
      <div className="mx-auto max-w-xl space-y-4 p-6">
        {back}
        <BoardsTurnedOff />
      </div>
    )
  }
  if (board.isPending) {
    return <p role="status" className="p-6 text-sm text-muted-foreground">{t('Loading board…')}</p>
  }
  if (board.isError) {
    // A board that is gone or out of reach stays that way, so only other failures offer a retry.
    const notFound = boardFailure(board.error).code === 'not_found'
    return (
      <div className="mx-auto max-w-xl space-y-4 p-6">
        {back}
        {notFound ? <h1 className="font-display text-xl font-semibold">{t('Board not found')}</h1> : null}
        <BoardRequestFailure error={board.error} action="load" retrying={board.isFetching} {...(notFound ? {} : { onRetry: () => { void board.refetch() } })} />
      </div>
    )
  }

  const canManage = canManageBoard(board.data.role)
  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border px-4 py-3 sm:px-6">
        {back}
        <h1 className="min-w-0 flex-1 basis-40 wrap-break-word font-display text-xl font-semibold sm:text-2xl">{board.data.name}</h1>
        <div className="flex flex-wrap items-center gap-2">
          <BoardRoleBadge access={board.data.role} />
          {canManage ? <BoardSettings board={board.data} /> : null}
        </div>
      </header>
      <BoardBody
        board={board.data} ticketId={ticketId}
        onTicketChange={(next) => setSearch((current) => {
          const params = new URLSearchParams(current)
          if (next === null) params.delete('ticket')
          else params.set('ticket', next)
          return params
        }, { replace: next === null })}
      />
    </div>
  )
}
