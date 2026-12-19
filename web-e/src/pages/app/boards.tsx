import { Link } from 'react-router-dom'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardRoleBadge } from '@/components/boards/board-role-badge'
import { useQuery } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { boardsStatusOptions } from '@/lib/boards-query'

export function BoardsPage() {
  const { t: translate } = useTranslation()
  const { user } = useAuth()
  const boards = useQuery(boardsStatusOptions(user?.tenant_id ?? null))

  return (
    <div className="mx-auto max-w-3xl space-y-5 p-4 sm:p-6">
      <h1 className="font-display text-2xl font-semibold">{translate('Boards')}</h1>
      {boards.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{translate('Loading boards…')}</p>
      ) : boards.isError ? (
        <BoardRequestFailure error={boards.error} action="load" retrying={boards.isFetching} onRetry={() => { void boards.refetch() }} />
      ) : !boards.data.enabled ? (
        <p className="text-sm text-muted-foreground">{translate('Boards are turned off for your organization.')}</p>
      ) : boards.data.items.length === 0 ? (
        <div className="space-y-1 text-sm">
          <p className="font-medium">{translate('No boards yet')}</p>
          <p className="max-w-prose text-muted-foreground">{translate('An organization admin creates boards in the admin console. When you are added to one, it appears here.')}</p>
        </div>
      ) : (
        <ul className="space-y-3">
          {boards.data.items.map((board) => (
            <li key={board.id}>
              <Link
                to={`/app/boards/${encodeURIComponent(board.id)}`}
                className="flex min-h-14 items-center justify-between gap-3 rounded-2xl border border-border bg-card px-4 py-3 transition-colors hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background motion-reduce:transition-none"
              >
                <span className="min-w-0 wrap-break-word font-medium">{board.name}</span>
                <BoardRoleBadge access={board.role} />
              </Link>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
