import { useState } from 'react'

import { useWorkspaceSession } from '@/hooks/session-workspace'
import { personInitials } from '@/lib/board-people'
import { cn } from '@/lib/utils'

/** A person's photo, or their initials when there is none or it does not load. Decorative: the name is always written beside it. */
export function BoardAvatar({ name, src, className }: { readonly name: string; readonly src: string | null; readonly className?: string }) {
  const scope = useWorkspaceSession()
  const [failed, setFailed] = useState(false)
  if (src !== null && !failed) {
    return (
      <img
        src={src} alt="" width={28} height={28} aria-hidden draggable={false} onError={scope.effect(() => setFailed(true))}
        className={cn('size-7 shrink-0 rounded-full object-cover outline outline-1 -outline-offset-1 outline-black/10 dark:outline-white/10', className)}
      />
    )
  }
  return (
    <span aria-hidden className={cn('inline-flex size-7 shrink-0 items-center justify-center rounded-full bg-muted text-[0.65rem] font-medium text-muted-foreground', className)}>
      {personInitials(name)}
    </span>
  )
}
