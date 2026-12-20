import { useId, useRef, useState, type FormEvent } from 'react'
import { toast } from 'sonner'

import { useBoardView } from '@/components/boards/board-view-context'
import { MentionComposer } from '@/components/boards/mention-composer'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { createCommentOptions } from '@/hooks/board-ticket-options'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import { mentionPayload, type MentionRef } from '@/lib/board-mentions'
import { boardFailureMessage } from '@/lib/boards-messages'

const MAX_COMMENT_LENGTH = 4000

/** The box under a ticket's comments. A post that failed is tried again under the same id, so one that did land is never posted twice. */
export function BoardCommentComposer({ ticketId }: { readonly ticketId: string }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const create = useMutation(createCommentOptions(scope.client, view.tenant, view.boardId, view.versions))
  const [text, setText] = useState('')
  const [refs, setRefs] = useState<readonly MentionRef[]>([])
  const [problem, setProblem] = useState<string | null>(null)
  const attempt = useRef<{ readonly id: string; readonly body: string } | null>(null)
  const id = useId()
  const body = text.trim()

  function submit(event: FormEvent) {
    event.preventDefault()
    if (body === '' || create.isPending) return
    const commentId = attempt.current?.body === body ? attempt.current.id : crypto.randomUUID()
    attempt.current = { id: commentId, body }
    setProblem(null)
    create.mutate({ ticketId, id: commentId, body, mentions: mentionPayload(body, refs) }, {
      onSuccess: () => {
        attempt.current = null
        setText('')
        setRefs([])
        toast.success(translate('Comment posted'))
      },
      onError: (error) => setProblem(boardFailureMessage(error, 'add-comment', translate)),
    })
  }

  return (
    <form onSubmit={submit} className="space-y-2">
      <Label htmlFor={id}>{translate('Add a comment')}</Label>
      <MentionComposer id={id} value={text} refs={refs} maxLength={MAX_COMMENT_LENGTH} className="min-h-20" onChange={(value, next) => { setText(value); setRefs(next) }} />
      {problem === null ? null : <p role="alert" className="text-sm text-destructive">{problem}</p>}
      <Button type="submit" disabled={body === '' || create.isPending}>{translate('Post comment')}</Button>
    </form>
  )
}
