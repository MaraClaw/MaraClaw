import type { ReactNode } from 'react'

import { Avatar } from '@/components/ui/avatar'
import { cn } from '@/lib/utils'

export type ChatSpeaker = {
  readonly name: string
  readonly avatar: string | null | undefined
  /** False until the conversation has loaded: the room is kept, so its arrival moves no line. */
  readonly known: boolean
}

/** An agent's bubble under its picture. The bubble keeps its full width, and a resize moves no row under the reader. */
export function AgentReply({ speaker, children }: { readonly speaker: ChatSpeaker | null; readonly children: ReactNode }) {
  return <div className="flex flex-col items-start gap-1">
    {speaker ? <Avatar name={speaker.name} src={speaker.avatar} kind="agent" className={cn('bg-(--chat-incoming) select-none', !speaker.known && 'invisible')} /> : null}
    {children}
  </div>
}
