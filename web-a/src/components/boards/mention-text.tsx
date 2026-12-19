import { Fragment, useMemo } from 'react'

import { mentionSegments, type MentionRef } from '@/lib/board-mentions'
import { cn } from '@/lib/utils'

/** A ticket's or comment's text, line breaks kept. Only the people the server resolved are marked; everything else, `@` text included, is plain text. */
export function MentionText({ text, mentions, className }: { readonly text: string; readonly mentions: readonly MentionRef[]; readonly className?: string }) {
  const segments = useMemo(() => mentionSegments(text, mentions), [text, mentions])
  return (
    <p className={cn('text-sm whitespace-pre-wrap wrap-break-word', className)}>
      {segments.map((segment, index) => (
        <Fragment key={index}>
          {segment.type === 'mention' ? <span data-mention className="rounded-md bg-primary/10 px-1 font-medium text-primary">{segment.text}</span> : segment.text}
        </Fragment>
      ))}
    </p>
  )
}
