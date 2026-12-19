import { useId, useMemo } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'

import { BoardComment } from '@/components/boards/board-comment'
import { BoardCommentComposer } from '@/components/boards/board-comment-composer'
import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { useBoardView } from '@/components/boards/board-view-context'
import { Button } from '@/components/ui/button'
import { useTranslation } from '@/hooks/use-translation'
import { distinctById } from '@/lib/board-ordering'
import { ticketCommentsOptions } from '@/lib/board-tickets-query'

/** A ticket's comments, oldest first, a page at a time, and the box that adds one. */
export function BoardTicketComments({ ticketId }: { readonly ticketId: string }) {
  const { t } = useTranslation()
  const { tenant, boardId } = useBoardView()
  const comments = useInfiniteQuery(ticketCommentsOptions(tenant, boardId, ticketId))
  const items = useMemo(() => distinctById(comments.data?.pages), [comments.data])
  const headingId = useId()

  return (
    <section aria-labelledby={headingId} className="space-y-4">
      <h3 id={headingId} className="text-sm font-medium">{t('Comments')}</h3>
      {comments.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{t('Loading comments…')}</p>
      ) : comments.isError && items.length === 0 ? (
        <BoardRequestFailure error={comments.error} action="load-comments" retrying={comments.isFetching} onRetry={() => { void comments.refetch() }} />
      ) : items.length === 0 ? (
        <p className="text-sm text-muted-foreground">{t('No comments yet.')}</p>
      ) : (
        <ul className="space-y-5">
          {items.map((comment) => <li key={comment.id}><BoardComment ticketId={ticketId} comment={comment} /></li>)}
        </ul>
      )}
      {comments.hasNextPage ? (
        <Button type="button" variant="outline" disabled={comments.isFetchingNextPage} onClick={() => { void comments.fetchNextPage() }}>
          {t('Load more comments')}
        </Button>
      ) : null}
      <BoardCommentComposer ticketId={ticketId} />
    </section>
  )
}
