import { useEffect, useId, useRef, useState } from 'react'
import { toast } from 'sonner'

import { useBoardView } from '@/components/boards/board-view-context'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { MentionComposer } from '@/components/boards/mention-composer'
import { MentionText } from '@/components/boards/mention-text'
import { Avatar } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { deleteCommentOptions, patchCommentOptions } from '@/hooks/board-ticket-options'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import { mentionPayload, type MentionRef } from '@/lib/board-mentions'
import { canDeleteComment, canEditComment } from '@/lib/board-people'
import type { BoardCommentOut } from '@/lib/board-tickets-api'
import { boardFailureMessage } from '@/lib/boards-messages'

const MAX_COMMENT_LENGTH = 4000

type Mode = 'view' | 'edit' | 'delete'

/** One comment. Its author edits it; its author and the board's admins delete it, after asking. */
export function BoardComment({ ticketId, comment }: { readonly ticketId: string; readonly comment: BoardCommentOut }) {
  const { t: translate, formatDate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const patch = useMutation(patchCommentOptions(scope.client, view.tenant, view.boardId, view.versions))
  const remove = useMutation(deleteCommentOptions(scope.client, view.tenant, view.boardId))
  const [mode, setMode] = useState<Mode>('view')
  const [draft, setDraft] = useState(comment.body)
  const [refs, setRefs] = useState<readonly MentionRef[]>(comment.mentions)
  const [problem, setProblem] = useState<string | null>(null)
  const editButton = useRef<HTMLButtonElement>(null)
  const deleteButton = useRef<HTMLButtonElement>(null)
  const confirmation = useRef<HTMLDivElement>(null)
  const returnTo = useRef<'edit' | 'delete' | null>(null)
  const editId = useId()
  const canEdit = canEditComment(comment, view.userId)
  const canDelete = canDeleteComment(view.access, comment, view.userId)
  const body = draft.trim()

  useEffect(() => {
    if (mode === 'delete') confirmation.current?.focus()
    if (mode === 'view' && returnTo.current !== null) {
      (returnTo.current === 'edit' ? editButton : deleteButton).current?.focus()
      returnTo.current = null
    }
  }, [mode])

  function leave(from: 'edit' | 'delete') {
    returnTo.current = from
    setProblem(null)
    setMode('view')
  }

  function startEditing() {
    setDraft(comment.body)
    setRefs(comment.mentions)
    setProblem(null)
    setMode('edit')
  }

  function save() {
    if (body === '' || body === comment.body) return
    setProblem(null)
    patch.mutate({ ticketId, commentId: comment.id, body, mentions: mentionPayload(body, refs) }, {
      onSuccess: () => leave('edit'),
      onError: (error) => setProblem(boardFailureMessage(error, 'edit-comment', translate)),
    })
  }

  function confirmDelete() {
    setProblem(null)
    remove.mutate({ ticketId, commentId: comment.id }, {
      onSuccess: () => toast.success(translate('Comment deleted')),
      onError: (error) => setProblem(boardFailureMessage(error, 'delete-comment', translate)),
    })
  }

  return (
    <article className="space-y-2">
      <header className="flex flex-wrap items-center gap-x-2 text-sm">
        <Avatar name={comment.author_name} src={comment.author_avatar_url} kind={comment.author_kind === 'agent' ? 'agent' : 'person'} />
        <span className="min-w-0 font-medium wrap-break-word">{comment.author_name}</span>
        {comment.author_kind === 'agent' ? <span className="text-xs text-muted-foreground">{translate('Agent')}</span> : null}
        <time dateTime={comment.created_at} className="text-xs text-muted-foreground">{formatDate(comment.created_at, { dateStyle: 'medium', timeStyle: 'short' })}</time>
        {comment.edited ? <span className="text-xs text-muted-foreground">{translate('Edited')}</span> : null}
      </header>
      {mode === 'edit' ? (
        <div {...escapeCancelsMark} onKeyDown={(event) => { if (!event.defaultPrevented) cancelOnEscape(event, () => leave('edit')) }} className="space-y-2">
          <Label htmlFor={editId} className="sr-only">{translate('Edit comment')}</Label>
          <MentionComposer id={editId} value={draft} refs={refs} maxLength={MAX_COMMENT_LENGTH} autoFocus onChange={(value, next) => { setDraft(value); setRefs(next) }} />
          {problem === null ? null : <p role="alert" className="text-sm text-destructive">{problem}</p>}
          <div className="flex gap-2">
            <Button type="button" disabled={body === '' || body === comment.body || patch.isPending} onClick={save}>{translate('Save comment')}</Button>
            <Button type="button" variant="ghost" onClick={() => leave('edit')}>{translate('Cancel')}</Button>
          </div>
        </div>
      ) : (
        <MentionText text={comment.body} mentions={comment.mentions} />
      )}
      {mode === 'delete' ? (
        <div
          ref={confirmation} tabIndex={-1} role="group" aria-label={translate('Delete this comment?')} {...escapeCancelsMark}
          onKeyDown={(event) => cancelOnEscape(event, () => leave('delete'))} className="space-y-2 rounded-xl border border-destructive/40 p-3 outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <p className="text-sm">{translate('Delete this comment? This cannot be undone.')}</p>
          {problem === null ? null : <p role="alert" className="text-sm text-destructive">{problem}</p>}
          <div className="flex gap-2">
            <Button type="button" variant="outline" disabled={remove.isPending} onClick={confirmDelete} className="border-destructive text-destructive hover:bg-destructive/10">
              {translate('Delete comment')}
            </Button>
            <Button type="button" variant="ghost" onClick={() => leave('delete')}>{translate('Cancel')}</Button>
          </div>
        </div>
      ) : null}
      {mode === 'view' && (canEdit || canDelete) ? (
        <div className="flex gap-1">
          {canEdit ? <Button ref={editButton} type="button" variant="ghost" onClick={startEditing}>{translate('Edit comment')}</Button> : null}
          {canDelete ? <Button ref={deleteButton} type="button" variant="ghost" onClick={() => { setProblem(null); setMode('delete') }}>{translate('Delete comment')}</Button> : null}
        </div>
      ) : null}
    </article>
  )
}
