import { memo, useLayoutEffect, useSyncExternalStore } from 'react'
import type { LiveStreamStore } from '@/lib/chat/live-stream'
import { AgentReply, type ChatSpeaker } from './agent-reply'
import { ChatMarkdown } from './markdown'
import { ResponseCopy } from './response-copy'

export const LiveReply = memo(function LiveReply({ speaker, store, onRender }: {
  readonly speaker: ChatSpeaker | null
  readonly store: LiveStreamStore
  readonly onRender: () => void
}) {
  const live = useSyncExternalStore(store.subscribe, store.getSnapshot)
  useLayoutEffect(() => { onRender() }, [live.text, onRender])
  return live.text ? <AgentReply speaker={speaker}>
    <article className="chat-bubble chat-agent-bubble ml-2 rounded-tl-none text-sm" aria-live="polite" aria-atomic="false">
      <ResponseCopy text={live.text} />
      <ChatMarkdown text={live.text} />
    </article>
  </AgentReply> : null
})
