import {
  BookmarkIcon, BugIcon, ChevronDownIcon, ChevronsDownIcon, ChevronsUpIcon, ChevronUpIcon, EqualIcon, SquareCheckIcon,
} from 'lucide-react'

import type { BoardTicketPriority, BoardTicketType } from '@/lib/board-ticket-kinds'
import { cn } from '@/lib/utils'

// The shape says which one it is; the colour only backs it up.
const types = {
  task: { Icon: SquareCheckIcon, tone: 'text-primary' },
  bug: { Icon: BugIcon, tone: 'text-destructive' },
  story: { Icon: BookmarkIcon, tone: 'text-muted-foreground' },
} as const satisfies Record<BoardTicketType, unknown>

const priorities = {
  highest: { Icon: ChevronsUpIcon, tone: 'text-destructive' },
  high: { Icon: ChevronUpIcon, tone: 'text-destructive' },
  medium: { Icon: EqualIcon, tone: 'text-primary' },
  low: { Icon: ChevronDownIcon, tone: 'text-muted-foreground' },
  lowest: { Icon: ChevronsDownIcon, tone: 'text-muted-foreground' },
} as const satisfies Record<BoardTicketPriority, unknown>

/** A ticket's type as a picture. Decorative: whoever draws it also writes the name. */
export function TicketTypeIcon({ type, className }: { readonly type: BoardTicketType; readonly className?: string }) {
  const { Icon, tone } = types[type]
  return <Icon aria-hidden data-ticket-type={type} className={cn('size-4 shrink-0', tone, className)} />
}

/** A ticket's priority as a picture. Decorative, like the type. */
export function TicketPriorityIcon({ priority, className }: { readonly priority: BoardTicketPriority; readonly className?: string }) {
  const { Icon, tone } = priorities[priority]
  return <Icon aria-hidden data-ticket-priority={priority} className={cn('size-4 shrink-0', tone, className)} />
}
