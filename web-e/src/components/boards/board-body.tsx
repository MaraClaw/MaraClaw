import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { useQuery } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { boardColumnsOptions } from '@/lib/boards-query'

/**
 * The board's main area, and the slot the ticket view fills: it owns the page's remaining height and its own
 * overflow container, so wide column rows scroll here and never move the page. For now it names the columns.
 */
export function BoardBody({ boardId, canManage }: { readonly boardId: string; readonly canManage: boolean }) {
  const { t: translate } = useTranslation()
  const { user } = useAuth()
  const columns = useQuery(boardColumnsOptions(user?.tenant_id ?? null, boardId))

  return (
    <section aria-label={translate('Board columns')} data-board-body className="min-h-0 flex-1 overflow-auto p-4 sm:p-6">
      {columns.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{translate('Loading columns…')}</p>
      ) : columns.isError ? (
        <BoardRequestFailure error={columns.error} action="load" retrying={columns.isFetching} onRetry={() => { void columns.refetch() }} />
      ) : columns.data.items.length === 0 ? (
        <p className="max-w-prose text-sm text-muted-foreground">
          {canManage
            ? translate('This board has no columns yet. Add the first one in Board settings.')
            : translate('This board has no columns yet. A board admin sets them up.')}
        </p>
      ) : (
        <ol className="flex min-h-full items-start gap-3">
          {columns.data.items.map((column) => (
            <li key={column.id} className="w-72 shrink-0 rounded-2xl bg-muted/50 p-3">
              <h2 className="wrap-break-word text-sm font-medium">{column.name}</h2>
            </li>
          ))}
        </ol>
      )}
    </section>
  )
}
