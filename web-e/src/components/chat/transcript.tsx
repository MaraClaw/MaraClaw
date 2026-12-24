import { useTranslation } from '@/hooks/use-translation'
import { CheckCheck } from 'lucide-react'
import { Fragment, memo, useCallback } from 'react'
import type { ChatTranscriptViewport } from '@/hooks/use-chat-scroll'
import { Button } from '@/components/ui/button'
import type { ChatLine } from '@/lib/chat/transcript'
import { cn } from '@/lib/utils'
import { AgentReply, type ChatSpeaker } from './agent-reply'
import { ChatMessageContent } from './message-content'


type RowProps = {
  readonly agentId: string
  /** The agent the replies are from; null when the conversation has more than one. */
  readonly speaker: ChatSpeaker | null
  readonly line: ChatLine
  readonly entry: string
  readonly slow: boolean
  readonly socketStopped: boolean
  /** A side question whose answer has not arrived. */
  readonly waiting: boolean
  readonly onRetry: (line: ChatLine) => void
}

const TranscriptRow = memo(function TranscriptRow({ agentId, speaker, line, entry, slow, socketStopped, waiting, onRetry }: RowProps) {
  const { t: translate, formatDate } = useTranslation()
  const date = line.created_at ? new Date(line.created_at) : null
  const hasTime = date !== null && Number.isFinite(date.getTime())
  const accepted = line.role === 'user' && !line.pending && (line.delivery === 'accepted'
    || (line.delivery === undefined && line.fromHistory && Boolean(line.message_id)))
  const bubble = <article data-chat-entry={entry} className={cn(
    'text-sm whitespace-pre-wrap',
    line.role === 'user' ? 'chat-bubble chat-user-bubble ml-auto mr-2 rounded-tr-none'
      : line.role === 'assistant' ? 'chat-bubble chat-agent-bubble ml-2 rounded-tl-none'
        : 'max-w-2xl rounded-2xl bg-muted px-3.5 py-2.5',
    line.role === 'tool' && 'bg-card text-muted-foreground',
  )}>
    <div data-chat-content><ChatMessageContent agentId={agentId} message={line} /></div>
    {line.delivery === 'rejected' || (line.delivery === 'unknown' && slow) ? <div className="mt-2 space-y-2">
      <p className="text-xs" role="status">{line.delivery === 'rejected' ? line.rejectionNotice : translate('Acceptance not confirmed.')}</p>
      {line.retryable !== false ? <Button type="button" size="sm" variant="outline" className="min-h-11" disabled={socketStopped} onClick={() => onRetry(line)}>
        {translate('Retry this message')}</Button> : null}
    </div> : null}
    {(line.role === 'user' || line.role === 'assistant') && (hasTime || accepted) ? <div data-chat-metadata className="chat-message-metadata">
      {hasTime ? <time dateTime={line.created_at ?? undefined}>{formatDate(date, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })}</time> : null}
      {accepted ? <CheckCheck role="img" aria-label={translate('Accepted')} className="size-3.5 shrink-0" /> : null}
    </div> : null}
  </article>
  return line.role === 'assistant' ? <AgentReply speaker={speaker}>{bubble}</AgentReply> : <>
    {bubble}
    {waiting ? <p role="status" className="mt-1 mr-2 text-right text-xs text-muted-foreground duration-200 ease-out animate-in fade-in motion-reduce:animate-none">
      {translate('Waiting for the side answer…')}</p> : null}
  </>
})

function MeasuredRow({ id, viewport, children }: { readonly id: string; readonly viewport: ChatTranscriptViewport; readonly children: React.ReactNode }) {
  const register = viewport.registerRow
  const ref = useCallback((element: HTMLDivElement | null) => register(id, element), [id, register])
  return <div ref={ref} data-transcript-row={id} className="flow-root pb-3"
    onFocusCapture={() => viewport.setFocused(id)}
    onBlurCapture={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) viewport.setFocused(null) }}>
    {children}
  </div>
}

export const ChatTranscript = memo(function ChatTranscript({ lines, viewport, awaiting, isSide, slow, ...props }: Omit<RowProps, 'line' | 'entry' | 'waiting'> & {
  readonly lines: readonly ChatLine[]; readonly viewport: ChatTranscriptViewport
  /** The side questions that have no answer yet. */
  readonly awaiting: ReadonlySet<string>
  readonly isSide: (line: ChatLine) => boolean
}) {
  const { rows, height, registerList } = viewport
  const bottom = rows.at(-1)
  const end = bottom ? bottom.top + bottom.height : 0
  return <div ref={registerList} className="flow-root">
    {rows.map((row, index) => {
      const previous = rows[index - 1]
      const gap = row.top - (previous ? previous.top + previous.height : 0)
      const line = lines[row.index]
      return <Fragment key={row.id}>
        {gap > 0 ? <div aria-hidden style={{ height: gap }} /> : null}
        <MeasuredRow id={row.id} viewport={viewport}>
          {line ? <TranscriptRow {...props} line={line} entry={row.id}
            // `slow` describes the running reply, which a side question is not part of.
            slow={slow && !isSide(line)}
            waiting={line.side_question_id !== undefined && awaiting.has(line.side_question_id)} /> : null}
        </MeasuredRow>
      </Fragment>
    })}
    {height > end ? <div aria-hidden style={{ height: height - end }} /> : null}
  </div>
})
