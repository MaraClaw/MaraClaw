import { useTranslation } from '@/hooks/use-translation'
import * as Dialog from '@radix-ui/react-dialog'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Info, Loader2, Paperclip, Send, X } from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { useOutletContext, useParams } from 'react-router-dom'
import { toast } from 'sonner'

import { AgentRuntimeLossNotice } from '@/components/agent-runtime-loss-notice'
import { RequestErrorToast } from '@/components/request-error-toast'
import { LiveReply } from '@/components/chat/live-reply'
import { ChatTranscript } from '@/components/chat/transcript'
import { HistoryControl } from '@/components/chat/history-control'
import { SessionList } from '@/components/chat/session-list'
import { SkillMentionInput } from '@/components/chat/skill-mention-input'
import { BackLink } from '@/components/ui/back-button'
import { Button } from '@/components/ui/button'
import { installedAgentSkillsOptions } from '@/hooks/agent-skills-options'
import { useChatHistory } from '@/hooks/use-chat-history'
import { useChatScroll } from '@/hooks/use-chat-scroll'
import {
  useInfiniteQuery as useWorkspaceInfiniteQuery,
  useMutation as useWorkspaceMutation,
  useQuery as useWorkspaceQuery,
} from '@/hooks/session-workspace'
import { authSession } from '@/lib/auth-session'
import { getSession, listSessionsPage, SESSION_PAGE_SIZE, type SessionListScope } from '@/lib/chat-sessions-api'
import { chatSessionKey, chatSessionsKey, distinctSessions } from '@/lib/chat-sessions-query'
import { createAttachmentSubmission } from '@/lib/chat/attachment-submission'
import { createLiveStreamStore } from '@/lib/chat/live-stream'
import { buildSkillMentionContent } from '@/lib/chat/skill-mentions'
import type { SessionOwner } from '@/lib/auth-session'
import { connectAgentChat, type ChatConnectionState, type ChatInbound, type ChatOutbound } from '@/lib/chat/ws-client'
import { acceptSubmission, appendCompletion, mergeServerHistory, type ChatLine as Line } from '@/lib/chat/transcript'
import { createChatSubmissions, type ChatSubmissions } from '@/lib/chat/submissions'
import { recoverRejectedTurn } from '@/lib/chat/turn-rejection'
import { applySideQuestionFrame, isSideQuestionRow, openSideQuestions } from '@/lib/chat/side-question'
import { isOwnConversation, isWritableSession } from '@/lib/chat/sessions'
import { ChatEventType, readOnlySessionId } from '@/lib/chat/protocol'
import { userFacingRequestError } from '@/lib/http'
import { startPollLoop } from '@/lib/poll-loop'
import { chatUploadLimit, formatUploadLimit, getUploadPolicy } from '@/lib/upload-policy-api'
import {
  createSession,
  uploadChatFile,
  type AgentOut,
} from '@/lib/workspace-api'

const FORWARDED_INFO = /forwarded to openclaw|waiting for response/i
const THINKING_TIMEOUT_MS = 90_000
// A live turn whose completion frame was lost is released once history ends in a reply and no chunk has arrived for this long.
const LIVE_QUIET_MS = 15_000
const LIVE_QUIET_CHECK_MS = 1_000

// A file chosen in the composer waits for Send; it belongs to one submissions ledger (owner, agent and conversation).
// `uploadId` is minted when the file is staged and names every upload attempt of it, so the engine can answer a repeat after a
// lost response with the first result; replacing or removing the file, or leaving its ledger, retires the id with the stage.
type StagedAttachment = { readonly file: File; readonly scope: ChatSubmissions; readonly uploadId: string }

function ThinkingStatus() {
  const { t: translate } = useTranslation()
  return (
    <p
      className="flex items-center gap-2 text-sm text-muted-foreground duration-200 ease-out animate-in fade-in motion-reduce:animate-none"
      role="status"
      aria-live="polite"
    >
      <span className="inline-flex items-center gap-1" aria-hidden>
        <span className="thinking-dot size-1.5 rounded-full bg-muted-foreground" />
        <span className="thinking-dot size-1.5 rounded-full bg-muted-foreground [animation-delay:160ms]" />
        <span className="thinking-dot size-1.5 rounded-full bg-muted-foreground [animation-delay:320ms]" />
      </span>
      {translate("Thinking")}</p>
  )
}

// allow: SIZE_OK — Existing route composition retains its view; scoped receipt state lives in lib/chat.
export function AgentChatPage() {
  const { t: translate, locale } = useTranslation()
  const { agent } = useOutletContext<{ agent: AgentOut }>()
  const { sessionId } = useParams()
  const queryClient = useQueryClient()
  const { token, user, owner } = useSyncExternalStore(authSession.subscribe, authSession.getSnapshot)
  const [mountedOwner] = useState(() => owner)
  const mountedRef = useRef(false)
  const isCurrent = useCallback((candidate: SessionOwner = owner) =>
    mountedRef.current && candidate === mountedOwner && authSession.isCurrent(candidate), [owner, mountedOwner])
  useLayoutEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const [draft, setDraft] = useState('')
  const [attachment, setAttachment] = useState<StagedAttachment | null>(null)
  const [uploading, setUploading] = useState<StagedAttachment | null>(null)
  // Block duplicate sends before React renders the cleared draft, without retaining sent files.
  const claimedAttachments = useRef(new WeakSet<StagedAttachment>())
  // The toast of the last failed upload belongs to that try: the retry or the end of the stage takes it down, and only it (a bare dismiss clears every toast).
  const uploadFailure = useRef<string | number | null>(null)
  const dismissUploadFailure = useCallback(() => {
    if (uploadFailure.current === null) return
    toast.dismiss(uploadFailure.current)
    uploadFailure.current = null
  }, [])
  useEffect(() => {
    if (attachment === null) dismissUploadFailure()
  }, [attachment, dismissUploadFailure])
  const [lines, setLines] = useState<Line[]>([])
  const [liveStore] = useState(createLiveStreamStore)
  useLayoutEffect(() => () => liveStore.reset(), [liveStore])
  const live = useSyncExternalStore(liveStore.subscribe, liveStore.hasLive)
  const liveTurnId = useSyncExternalStore(liveStore.subscribe, () => liveStore.getSnapshot().turnId)
  const [thinking, setThinking] = useState('')
  const [busy, setBusy] = useState(false)
  const [slow, setSlow] = useState(false)
  const [retryStartedAt, setRetryStartedAt] = useState<number | null>(null)
  const [socketReady, setSocketReady] = useState(0)
  const [socketStopped, setSocketStopped] = useState(false)
  const [connection, setConnection] = useState<ChatConnectionState>('connecting')
  const [readOnlyId, setReadOnlyId] = useState<string | null>(null)
  const [info, setInfo] = useState<string | null>(null)
  const sendRef = useRef<((payload: ChatOutbound) => void) | null>(null)
  // The latest `connection`, readable after an await, where the render's value is stale.
  const connectionRef = useRef<ChatConnectionState>('connecting')
  const retryRef = useRef<(() => void) | null>(null)
  const queuedSendRef = useRef<{ readonly line: Line; readonly sessionId?: string } | null>(null)
  const threadRef = useRef<HTMLDivElement | null>(null)
  const composerRef = useRef<HTMLTextAreaElement | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const linesRef = useRef<Line[]>([])
  const rejectedTurnRef = useRef(false)
  const historyCountRef = useRef(0)
  const historyTailRoleRef = useRef<string | undefined>(undefined)
  const historyTailEntryRef = useRef<string | undefined>(undefined)
  const lastChunkAtRef = useRef(0)
  const historySessionRef = useRef<string | undefined>(undefined)
  const updateLines = useCallback((update: Line[] | ((previous: Line[]) => Line[])) => {
    const next = typeof update === 'function' ? update(linesRef.current) : update
    linesRef.current = next
    setLines(next)
  }, [])

  useLayoutEffect(() => authSession.subscribe(() => {
    if (authSession.isCurrent(owner)) return
    sendRef.current = null
    queuedSendRef.current = null
  }), [owner])

  const listScope: SessionListScope = user?.role === 'org_admin' ? 'all' : 'mine'
  const sessionsQuery = useWorkspaceInfiniteQuery<Awaited<ReturnType<typeof listSessionsPage>>, Error, string | null>({
    queryKey: chatSessionsKey(agent.id, listScope),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }) => listSessionsPage(agent.id, listScope, { cursor: pageParam, limit: SESSION_PAGE_SIZE, owner, signal }),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: authSession.isCurrent(mountedOwner) && Boolean(token),
  })
  const loadedSessions = useMemo(() => distinctSessions(sessionsQuery.data?.pages), [sessionsQuery.data])

  const uploadPolicy = useWorkspaceQuery({
    queryKey: ['upload-policy'],
    queryFn: ({ signal }) => getUploadPolicy({ signal, owner }),
    retry: false,
  })
  const upload = useWorkspaceMutation({ mutationFn: ({ file, uploadId }: StagedAttachment) => uploadChatFile(file, agent.id, uploadId) })

  const ownSessionQuery = useQuery({
    queryKey: ['own-session', agent.id],
    queryFn: () => createSession(agent.id),
    enabled: authSession.isCurrent(mountedOwner) && Boolean(token) && !sessionId,
    refetchOnMount: 'always',
  })
  const activeId = sessionId ?? ownSessionQuery.data?.id
  const loadedSession = loadedSessions.find((session) => session.id === activeId)
  // A URL-opened session may sit on a page that is not loaded yet: ask the server, which re-checks access.
  const lookupQuery = useWorkspaceQuery({
    queryKey: chatSessionKey(agent.id, sessionId ?? ''),
    queryFn: ({ signal }) => getSession(agent.id, sessionId ?? '', { owner, signal }),
    enabled: authSession.isCurrent(mountedOwner) && Boolean(token) && Boolean(sessionId) && !sessionsQuery.isPending && !loadedSession,
    retry: false,
  })
  const activeSession = loadedSession ?? lookupQuery.data
    ?? (ownSessionQuery.data?.id === activeId ? ownSessionQuery.data : undefined)
  // A URL-opened session stays read-only until the engine says otherwise; the caller's own conversation is writable
  // while it is being created, so text typed meanwhile is queued for it.
  const writable = readOnlyId !== activeId
    && (sessionId ? isWritableSession(activeSession) : activeSession?.writable !== false)
  const resolving = Boolean(sessionId) && activeSession === undefined && !lookupQuery.isError
  // Two agents talk in an agent-to-agent conversation and its history does not say which one wrote a line.
  const agentToAgent = activeSession?.source_channel === 'agent'
  // The engine takes `/btw` and `/side` only in a web chat; a conversation still being opened is the member's own one.
  const webChat = (activeSession?.source_channel ?? 'web') === 'web'
  // A side question runs beside the main turn, so its rows say nothing about that turn.
  const isAside = useCallback((row: Parameters<typeof isSideQuestionRow>[0]) => isSideQuestionRow(row, webChat), [webChat])
  const awaiting = useMemo(() => openSideQuestions(lines), [lines])
  const awaitingAside = awaiting.size > 0
  const speakerKnown = !sessionId || activeSession !== undefined
  const speaker = useMemo(() => agentToAgent ? null : { name: agent.name, avatar: agent.avatar_url, known: speakerKnown },
    [agentToAgent, agent.name, agent.avatar_url, speakerKnown])
  const installedSkillsQuery = useWorkspaceQuery({
    ...installedAgentSkillsOptions(agent.id),
    enabled: authSession.isCurrent(mountedOwner) && Boolean(token) && writable,
  })
  // Connected channels can add turns to your own conversation, so it refreshes even when idle.
  const own = activeSession !== undefined && isOwnConversation(activeSession, user?.id)
  const submissions = useMemo(() => createChatSubmissions(owner, agent.id, activeId), [owner, agent.id, activeId])
  // An unaccepted message of the main turn.
  const turnPending = useCallback(() => submissions.pending().some((payload) =>
    !isAside({ role: 'user', content: payload.display_content ?? payload.content, attachments: payload.attachments })),
  [submissions, isAside])
  const submissionScopeRef = useRef(submissions)
  const activeSessionRef = useRef(activeId)
  const staged = attachment?.scope === submissions ? attachment : null
  const sending = staged !== null && uploading === staged
  useLayoutEffect(() => {
    const previous = submissionScopeRef.current
    if (previous !== submissions) {
      // Only the default route's own conversation resolving carries the staged file over; any other change drops it.
      const resolvedOwn = !sessionId && activeId !== undefined && previous.matches(owner, agent.id, undefined)
      previous.retire()
      setAttachment((current) => current?.scope === previous && resolvedOwn ? { ...current, scope: submissions } : null)
    }
    submissionScopeRef.current = submissions
    const queued = queuedSendRef.current
    if (queued && queued.sessionId === undefined && activeSessionRef.current === undefined && !sessionId && activeId) {
      queuedSendRef.current = { ...queued, sessionId: activeId }
    }
    if (activeSessionRef.current !== activeId && (activeSessionRef.current !== undefined || sessionId)) {
      updateLines([])
      historyCountRef.current = 0
      rejectedTurnRef.current = false
      liveStore.reset()
      setThinking('')
      setInfo(null)
      setBusy(false)
      setSlow(false)
      setRetryStartedAt(null)
    }
    activeSessionRef.current = activeId
    if (queuedSendRef.current?.sessionId !== activeId) queuedSendRef.current = null
    const unsubscribe = authSession.subscribe(() => {
      if (!authSession.isCurrent(owner)) submissions.retire()
    })
    return () => {
      unsubscribe()
      queueMicrotask(() => {
        if (!mountedRef.current || submissionScopeRef.current !== submissions) submissions.retire()
      })
    }
  }, [activeId, owner, agent.id, submissions, sessionId, updateLines, liveStore])

  useEffect(() => {
    if (!isCurrent() || !submissions.active || !ownSessionQuery.error || activeId || sessionId) return
    const queued = queuedSendRef.current
    if (!queued) return
    queuedSendRef.current = null
    setDraft(queued.line.composerText ?? queued.line.content)
    updateLines([])
    setBusy(false)
  }, [ownSessionQuery.error, activeId, sessionId, isCurrent, submissions, updateLines])

  const historyQuery = useChatHistory(agent.id, activeId, authSession.isCurrent(mountedOwner) && Boolean(token))
  const threadScroll = useChatScroll(threadRef, {
    scope: `${agent.id}:${activeId ?? ''}`, ready: historyQuery.data !== undefined,
    hasEarlier: historyQuery.hasEarlier, loadingEarlier: historyQuery.loadingEarlier,
    earlierError: historyQuery.earlierError, loadEarlier: historyQuery.loadEarlier,
    retainLatest: historyQuery.retainLatest,
  }, lines)

  useEffect(() => {
    if (!isCurrent(owner) || !historyQuery.data) return
    const firstLoad = historySessionRef.current === undefined
    const switched = !firstLoad && historySessionRef.current !== activeId
    historySessionRef.current = activeId
    historyCountRef.current = historyQuery.data.length
    const tail = historyQuery.data.findLast((row) => !isAside(row))
    historyTailRoleRef.current = tail?.role
    const previousTailEntry = historyTailEntryRef.current
    historyTailEntryRef.current = tail?.entry_id
    submissions.reconcile(historyQuery.data)
    const retainedEntries = new Set(historyQuery.data.map((row) => row.entry_id))
    const local = switched ? [] : linesRef.current.filter((row) => !row.fromHistory || (row.entry_id !== undefined && retainedEntries.has(row.entry_id)))
    const next = mergeServerHistory(historyQuery.data, local)
    updateLines(next)
    if (switched || !writable) {
      rejectedTurnRef.current = false
      if (switched) liveStore.reset()
      else liveStore.clear()
      setThinking('')
      setInfo(null)
      setBusy(false)
      setSlow(false)
      return
    }
    const { turnId: liveTurn, gap } = liveStore.latest()
    const turn = next.filter((row) => !isAside(row))
    const last = turn.at(-1)
    if (liveTurn === null && !turn.some((row) => row.pending) && last?.role === 'assistant') {
      // A turn paused before it showed anything has no quiet timer, so a reply saved since then is what retires it.
      if (gap !== null && !firstLoad && historyTailEntryRef.current !== previousTailEntry) liveStore.clear(gap.turnId)
      setBusy(false)
      setInfo(null)
      setThinking('')
    } else if (!rejectedTurnRef.current && last?.role === 'user' && last.delivery !== 'rejected') {
      setBusy(true)
    }
  }, [historyQuery.data, activeId, writable, owner, isCurrent, updateLines, submissions, liveStore, isAside])

  useEffect(() => {
    if (!isCurrent(owner) || (!busy && !own && !awaitingAside) || !activeId) return
    const queryKey = ['messages', agent.id, activeId]
    return startPollLoop({
      cadence: 5000,
      tick: async () => {
        if (!isCurrent() || !submissions.active) return
        await queryClient.invalidateQueries({ queryKey })
        const refreshed = queryClient.getQueryState(queryKey)
        if (refreshed?.status === 'error') throw refreshed.error
      },
    })
  }, [busy, own, awaitingAside, activeId, agent.id, queryClient, owner, isCurrent, submissions])

  useEffect(() => {
    if (!isCurrent(owner) || liveTurnId === null) return
    const timer = window.setInterval(() => {
      if (!isCurrent() || !submissions.active || liveStore.latest().turnId !== liveTurnId) return
      const rows = linesRef.current.filter((row) => !isAside(row))
      if (historyTailRoleRef.current !== 'assistant' || rows.some((row) => row.pending)) return
      if (rows.findLast((row) => row.role === 'user' || row.role === 'assistant')?.role !== 'assistant') return
      if (Date.now() - lastChunkAtRef.current < LIVE_QUIET_MS) return
      liveStore.clear(liveTurnId)
      setThinking('')
      setInfo(null)
      setSlow(false)
      setBusy(false)
    }, LIVE_QUIET_CHECK_MS)
    return () => window.clearInterval(timer)
  }, [liveTurnId, owner, isCurrent, submissions, liveStore, isAside])

  useEffect(() => {
    if (!isCurrent(owner) || !busy) return
    const delay = retryStartedAt === null ? THINKING_TIMEOUT_MS : Math.max(0, retryStartedAt + THINKING_TIMEOUT_MS - Date.now())
    const timer = window.setTimeout(() => {
      if (!isCurrent() || !submissions.active) return
      setSlow(true)
      setThinking('')
    }, delay)
    return () => window.clearTimeout(timer)
  }, [busy, owner, isCurrent, submissions, retryStartedAt])

  useEffect(() => {
    if (!isCurrent(owner) || !socketReady) return
    const queued = queuedSendRef.current
    const sendFn = sendRef.current
    if (!queued || queued.sessionId !== activeId || !queued.line.submission || !sendFn || !activeId || historyQuery.isLoading) return
    queuedSendRef.current = null
    updateLines((prev) => prev.includes(queued.line) ? prev : [...prev, queued.line])
    if (!isAside(queued.line)) {
      rejectedTurnRef.current = false
      setBusy(true)
      setInfo(null)
    }
    sendFn(queued.line.submission)
  }, [activeId, historyQuery.isLoading, socketReady, owner, isCurrent, updateLines, isAside])

  useEffect(() => {
    if (!isCurrent() || !token || !activeId || !writable || historyQuery.isLoading || historyQuery.isError) return
    let greeted = false
    let active = true
    const current = () => active && isCurrent() && submissions.active && activeSessionRef.current === activeId
    const isAsideSubmission = (id: string) => linesRef.current.some((line) => line.client_submission_id === id && isAside(line))
    const conn = connectAgentChat(agent.id, activeId, {
      owner, submissions,
      onReconnect() {
        if (!current()) return
        void queryClient.invalidateQueries({ queryKey: ['messages', agent.id, activeId] })
      },
      onConnectionState(state) {
        if (!current()) return
        connectionRef.current = state
        setConnection(state)
      },
      onEvent(event: ChatInbound) {
        if (!current()) return
        // The refusal names the caller's own conversation, where they can write; the active session is the read-only one.
        if (readOnlySessionId(event) !== undefined) {
          setReadOnlyId(activeId)
          updateLines((previous) => previous.map((line) => line.role === 'user' && line.pending && line.delivery !== 'accepted'
            ? { ...line, pending: false, delivery: 'rejected', retryable: false, rejectionNotice: translate('Message not sent. This conversation is read-only.') }
            : line))
          setBusy(false)
          setThinking('')
          setSocketStopped(true)
          sendRef.current = null
          queuedSendRef.current = null
          conn.close()
          return
        }
        const textContent = 'content' in event && typeof event.content === 'string' ? event.content : ''
        switch (event.type) {
        case ChatEventType.TURN_ACCEPTED: {
          const aside = isAsideSubmission(event.client_submission_id)
          updateLines((previous) => acceptSubmission(previous, event, aside))
          if (!aside) {
            setBusy(true)
            setInfo(null)
          }
          return
        }
        case ChatEventType.CONNECTED: {
          const sentKey = `maraclaw-onboarding-sent:${agent.id}`
          const alreadySent =
            typeof sessionStorage !== 'undefined' && sessionStorage.getItem(sentKey) === '1'
          if (agent.onboarded_for_me === false && !greeted && !alreadySent && historyCountRef.current === 0) {
            greeted = true
            sessionStorage.setItem(sentKey, '1')
            conn.send({ kind: 'onboarding_trigger' })
          }
          return
        }
        case ChatEventType.CHUNK: {
          if (liveStore.chunk(event)) {
            lastChunkAtRef.current = Date.now()
            setBusy(true)
          }
          return
        }
        case ChatEventType.THINKING: {
          setThinking((prev) => isCurrent() ? prev + textContent : prev)
          return
        }
        case ChatEventType.TOOL_CALL: {
          updateLines((prev) => isCurrent() ? [
            ...prev,
            {
              role: 'tool',
              content: `${event.name ?? 'tool'} · ${event.status ?? ''}${event.result ? `\n${(typeof event.result === 'string' ? event.result : JSON.stringify(event.result)).slice(0, 400)}` : ''}`,
            },
          ] : prev)
          return
        }
        case ChatEventType.WORKSPACE_DRAFT: {
          setInfo(event.name ? translate('Editing {name}…', { name: event.name }) : translate('Editing a file…'))
          return
        }
        case ChatEventType.STATUS: {
          if (textContent === 'thinking') setBusy(true)
          return
        }
        case ChatEventType.INFO: {
          const text = textContent
          if (FORWARDED_INFO.test(text)) {
            setBusy(true)
            return
          }
          setInfo(text || null)
          return
        }
        case ChatEventType.TURN_REJECTED: {
          const recovery = recoverRejectedTurn(linesRef.current, event)
          if (!recovery.matched) {
            if (!('client_submission_id' in event)) setInfo(recovery.notice)
            return
          }
          updateLines(recovery.lines)
          // A refused side question is not a refused turn: the running reply goes on.
          if (!('client_submission_id' in event && isAsideSubmission(event.client_submission_id))) {
            rejectedTurnRef.current = true
            liveStore.clear()
            setThinking('')
            setInfo(null)
            setBusy(false)
          }
          composerRef.current?.focus()
          return
        }
        case ChatEventType.ERROR: {
          setInfo(textContent || translate('Chat error'))
          setThinking('')
          setBusy(false)
          if (turnPending()) setSlow(true)
          return
        }
        case ChatEventType.DONE: {
          // A side question's echo and answer change neither the preview nor the running turn.
          const aside = applySideQuestionFrame(linesRef.current, event)
          if (aside) {
            updateLines(aside)
            if (event.role === 'assistant') void queryClient.invalidateQueries({ queryKey: ['messages', agent.id, activeId] })
            return
          }
          const currentLive = liveStore.latest()
          const unrelated = event.turn_id != null && currentLive.turnId !== null && event.turn_id !== currentLive.turnId
          const content = textContent || (unrelated ? '' : currentLive.text)
          const role = event.role ?? 'assistant'
          if (content || event.attachments?.length) {
            updateLines((prev) => {
              if (!isCurrent()) return prev
              return appendCompletion(prev, {
                role, content,
                ...(event.message_id == null ? {} : { message_id: event.message_id }),
                ...(event.entry_id == null ? {} : { entry_id: event.entry_id }),
                ...(event.attachments == null ? {} : { attachments: event.attachments }),
              })
            })
          }
          liveStore.clear(event.turn_id)
          if (!unrelated) {
            setThinking('')
            setBusy(false)
          }
          void queryClient.invalidateQueries({ queryKey: ['messages', agent.id, activeId] })
          return
        }
        case ChatEventType.ONBOARDED: {
          sessionStorage.setItem(`maraclaw-onboarding-sent:${agent.id}`, '1')
          void queryClient.invalidateQueries({ queryKey: ['agent', agent.id] })
          return
        }
        case ChatEventType.TRIGGER_NOTIFICATION:
        case ChatEventType.HEARTBEAT:
          return
        default: {
          const unreachable: never = event
          throw new Error(`Unhandled chat event: ${JSON.stringify(unreachable)}`)
        }
        }
      },
      onClose(code) {
        if (!current()) return
        if (code === 4001) toast.error(translate("Session expired. Sign in again."))
        if (code === 4003) toast.error(translate("This agent is expired or you cannot use it."))
        if (code === 4029) toast.error(translate("Too many chat tabs are open for your account. Close one and this tab will reconnect."), { id: 'chat-socket-limit' })
        if (code === 4001 || code === 4003) {
          if (sendRef.current === conn.send) sendRef.current = null
          setSocketStopped(true)
          setBusy(false)
          setThinking('')
        }
      },
    })
    sendRef.current = conn.send
    retryRef.current = conn.retry
    queueMicrotask(() => {
      if (!isCurrent() || sendRef.current !== conn.send) return
      setSocketStopped(false)
      setSocketReady((n) => isCurrent() ? n + 1 : n)
    })
    return () => {
      active = false
      if (sendRef.current === conn.send) sendRef.current = null
      if (retryRef.current === conn.retry) retryRef.current = null
      connectionRef.current = 'connecting'
      setConnection('connecting')
      conn.close()
    }
  }, [agent.id, agent.onboarded_for_me, activeId, writable, token, owner, queryClient, historyQuery.isLoading, historyQuery.isError, isCurrent, updateLines, submissions, liveStore, translate, isAside, turnPending])

  const currentTurn = lines.findLast((line) => !isAside(line) && (line.role === 'user' || line.role === 'assistant'))
  const accepted = currentTurn?.role === 'user' && (currentTurn.delivery === 'accepted'
    || (currentTurn.fromHistory && Boolean(currentTurn.message_id)))
  // A side question may be sent while the agent works; with a file it is an ordinary turn, which waits.
  const asksAside = !staged && isAside({ role: 'user', content: draft.trim() })
  const blocked = busy && !asksAside
  // Only one message can wait for the conversation to open.
  const queueTaken = !activeId && lines.some((line) => line.pending)

  async function send() {
    if (!isCurrent() || !writable || !submissions.active || blocked) return
    const text = draft.trim()
    if (!text && !staged) return
    if (!token) {
      toast.error(translate("Sign in again to send."))
      return
    }
    if (staged) {
      await sendWithAttachment(staged)
      return
    }
    const content = buildSkillMentionContent(draft, installedSkillsQuery.data ?? [])
    const submission = Object.freeze({ client_submission_id: crypto.randomUUID(), ...content })
    const pendingLine: Line = { role: 'user', content: content.display_content ?? content.content, composerText: draft, pending: true,
      client_submission_id: submission.client_submission_id, submission, delivery: 'unknown', created_at: new Date().toISOString() }
    if (!asksAside) {
      setSlow(false)
      setRetryStartedAt(null)
    }
    if (!activeId) {
      if (queuedSendRef.current || ownSessionQuery.isError) return
      queuedSendRef.current = { line: pendingLine }
      setDraft('')
      if (!asksAside) {
        rejectedTurnRef.current = false
        setBusy(true)
        setInfo(null)
      }
      updateLines([pendingLine])
      return
    }
    if (!sendRef.current) {
      toast.error(translate("Chat is not connected yet. Try again in a moment."))
      return
    }
    setDraft('')
    updateLines((prev) => [...prev, pendingLine])
    if (!asksAside) {
      rejectedTurnRef.current = false
      setBusy(true)
      setInfo(null)
    }
    sendRef.current(submission)
  }

  // Uploads on Send, then emits one submission carrying the typed prose and the file; a failure keeps both for another try.
  async function sendWithAttachment(attached: StagedAttachment) {
    if (claimedAttachments.current.has(attached)) return
    if (!sendRef.current) {
      toast.error(translate("Chat is not connected yet. Try again in a moment."))
      return
    }
    const scope = attached.scope
    const current = () => isCurrent() && scope.active && submissionScopeRef.current === scope
    const snapshot = draft
    const prose = snapshot.trim() ? buildSkillMentionContent(snapshot, installedSkillsQuery.data ?? []) : undefined
    claimedAttachments.current.add(attached)
    dismissUploadFailure()
    setUploading(attached)
    setSlow(false)
    setRetryStartedAt(null)
    let sent = false
    try {
      const uploaded = await upload.mutateAsync(attached)
      if (!current()) return
      // A socket lost during the upload would queue the message and resend it unasked after the reconnect; keep the draft editable instead.
      const sendFn = connectionRef.current === 'connected' ? sendRef.current : null
      if (!sendFn) {
        toast.error(translate("Chat is not connected yet. Try again in a moment."))
        return
      }
      const submission = createAttachmentSubmission(uploaded, prose)
      const pendingLine: Line = { role: 'user', content: submission.display_content ?? submission.content, file_name: uploaded.filename,
        attachments: submission.attachments, ...(prose ? { composerText: snapshot } : {}), pending: true,
        client_submission_id: submission.client_submission_id, submission, delivery: 'unknown', created_at: new Date().toISOString() }
      updateLines((prev) => [...prev, pendingLine])
      setAttachment((staging) => staging === attached ? null : staging)
      setDraft((text) => text === snapshot ? '' : text)
      rejectedTurnRef.current = false
      setBusy(true)
      setInfo(null)
      sendFn(submission)
      sent = true
    } catch (error) {
      if (current()) uploadFailure.current = toast.error(userFacingRequestError(error, translate("Upload failed")))
    } finally {
      if (!sent) claimedAttachments.current.delete(attached)
      if (isCurrent()) setUploading((pending) => pending === attached ? null : pending)
    }
  }

  function stageFile(file: File) {
    if (!isCurrent() || !writable || !submissions.active || !uploadPolicy.isSuccess || busy || sending) return
    const limit = chatUploadLimit(file.name, uploadPolicy.data)
    if (file.size > limit) {
      toast.error(translate("File exceeds the {limit} chat upload limit.", { limit: formatUploadLimit(limit, locale) }))
      return
    }
    setAttachment({ file, scope: submissions, uploadId: crypto.randomUUID() })
    composerRef.current?.focus()
  }

  function removeAttachment() {
    if (!isCurrent() || sending) return
    setAttachment(null)
    composerRef.current?.focus()
  }

  const retry = useCallback((line: Line) => {
    if (!isCurrent() || !writable || !submissions.active || !line.submission || line.delivery === 'accepted'
      || line.retryable === false || !sendRef.current) return
    updateLines((previous) => previous.map((row) => row === line ? { ...row, delivery: 'unknown', pending: true } : row))
    if (!isAside(line)) {
      rejectedTurnRef.current = false
      setBusy(true)
      setSlow(false)
      setRetryStartedAt(Date.now())
      setInfo(null)
    }
    sendRef.current(line.submission)
  }, [isCurrent, writable, submissions, updateLines, isAside])

  const offline = !socketStopped && connection === 'offline'
  const suspended = !socketStopped && connection === 'suspended'

  return (
      <section className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden">
        {!writable && !resolving ? <div className="flex shrink-0 items-center gap-2 border-b border-border px-4 py-1 text-sm text-muted-foreground">
          <BackLink to={`/app/agents/${agent.id}/chat`} variant="ghost" className="-ms-3.5" label={translate("Return to your conversation")} />
          <p>{translate("This conversation is read-only.")}</p>
        </div> : null}
        <div className={offline || suspended ? 'flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-border px-4 py-2' : undefined}>
          <p role="status" className="text-xs text-muted-foreground">
            {suspended ? translate("Connection to the agent was lost.")
              : offline ? translate("You’re offline. Chat will reconnect when your connection is back.") : ''}</p>
          {suspended ? <Button type="button" size="sm" variant="outline" className="h-11"
            onClick={() => { if (isCurrent()) retryRef.current?.() }}>{translate("Retry connection")}</Button> : null}
        </div>
        <AgentRuntimeLossNotice agent={agent} className="mx-4 mt-4 shrink-0" />
        <div
          ref={threadRef}
          onScroll={threadScroll.onScroll}
          className="chat-thread min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-y-contain p-4 [overflow-anchor:none]"
          aria-busy={busy}
        >
          <SessionList agentId={agent.id} userId={user?.id} sessions={loadedSessions} activeId={activeId} hasMore={Boolean(sessionsQuery.hasNextPage)}
            loadingMore={sessionsQuery.isFetchingNextPage} error={sessionsQuery.isFetchNextPageError ? sessionsQuery.error : null}
            onLoadMore={() => { if (isCurrent() && !sessionsQuery.isFetching) void sessionsQuery.fetchNextPage({ cancelRefetch: false }) }} />
          {sessionsQuery.isError && !sessionsQuery.isFetchNextPageError ? <RequestErrorToast error={sessionsQuery.error} message="Could not load conversations. Try again." /> : null}
          {lookupQuery.isError ? <RequestErrorToast error={lookupQuery.error} message="Could not open this conversation. Check your access and try again." /> : null}
          <HistoryControl ready={historyQuery.data !== undefined} loading={Boolean(activeId) && historyQuery.isLoading}
            error={historyQuery.error} hasEarlier={historyQuery.hasEarlier} loadingEarlier={historyQuery.loadingEarlier}
            earlierError={historyQuery.earlierError} onRefresh={() => { if (isCurrent()) void historyQuery.refetch() }}
            onLoadEarlier={() => { if (isCurrent()) threadScroll.loadEarlier() }} />
          {!sessionId && ownSessionQuery.error ? <div className="space-y-2">
            <RequestErrorToast error={ownSessionQuery.error} message="Could not open your conversation." />
            <Button size="sm" variant="outline" className="h-11" onClick={() => { if (isCurrent()) void ownSessionQuery.refetch() }}>{translate("Retry your conversation")}</Button>
          </div> : null}
          <ChatTranscript lines={lines} viewport={threadScroll} agentId={agent.id} speaker={speaker} slow={slow} socketStopped={socketStopped} onRetry={retry}
            awaiting={awaiting} isSide={isAside} />
          {thinking ? <p className="text-xs text-muted-foreground italic">{thinking}</p> : null}
          <LiveReply speaker={speaker} store={liveStore} onRender={threadScroll.updateScroll} />
          {busy && !live && !slow && !((offline || suspended) && !accepted) ? <ThinkingStatus /> : null}
          <p role="status" className="text-xs text-muted-foreground">
            {busy && !live && slow && accepted
              ? translate("Accepted. The reply is taking longer than usual. No need to send again.")
              : busy && !live && accepted ? translate("Accepted. Waiting for a reply.")
                : busy && !live && slow && !turnPending() ? translate("The reply is taking longer than usual.") : ''}
          </p>
          {info ? <p className="text-xs text-muted-foreground">{info}</p> : null}
        </div>
        {writable ? <form
          className="shrink-0 border-t border-border bg-background p-3"
          onSubmit={(event) => {
            event.preventDefault()
            void send()
          }}
        >
          <SkillMentionInput
            key={agent.id}
            agentName={agent.name}
            textareaRef={composerRef}
            value={draft}
            onValueChange={(value) => { if (isCurrent()) setDraft(value) }}
            onSend={() => { void send() }}
            skillsQuery={installedSkillsQuery}
            isCurrent={isCurrent}
            toolbar={<>{staged ? <div className="flex min-w-0 items-center gap-1 px-2 pt-2">
              <p className="flex min-w-0 items-center gap-2 rounded-lg bg-muted px-3 py-2 text-sm">
                <Paperclip className="size-4 shrink-0 text-muted-foreground" aria-hidden />
                <span className="min-w-0 wrap-anywhere">{staged.file.name}</span>
              </p>
              <Button type="button" variant="ghost" size="icon" className="size-11 shrink-0" disabled={sending}
                title={translate("Remove {name}", { name: staged.file.name })} aria-label={translate("Remove {name}", { name: staged.file.name })}
                onClick={removeAttachment}>
                <X className="size-4" aria-hidden />
              </Button>
              <span role="status" className="sr-only">{sending ? translate("Uploading {name}…", { name: staged.file.name }) : ''}</span>
            </div> : null}<div className="flex items-center justify-between gap-2 p-2">
              <div className="flex items-center gap-2">
                <input
                  ref={fileInputRef}
                  type="file"
                  className="hidden"
                  aria-label={translate("Attach a file")}
                  aria-describedby="chat-upload-policy"
                  disabled={busy || sending || socketStopped || !uploadPolicy.isSuccess}
                  onChange={(event) => {
                    if (!isCurrent()) return
                    const file = event.target.files?.[0]
                    if (file) stageFile(file)
                    event.target.value = ''
                  }}
                />
                <Button type="button" variant="ghost" size="icon" className="size-11" title={translate("Attach a file")}
                  disabled={busy || sending || socketStopped || !uploadPolicy.isSuccess}
                  onClick={() => fileInputRef.current?.click()}>
                  <Paperclip className="size-5" aria-hidden />
                  <span className="sr-only">{translate("Attach a file")}</span>
                </Button>
                <Dialog.Root modal={false}>
                  <Dialog.Trigger asChild>
                    <Button type="button" variant="ghost" size="icon" className="size-11" title={translate("Attachment limits")}>
                      <Info className="size-5" aria-hidden />
                      <span className="sr-only">{translate("Attachment limits")}</span>
                    </Button>
                  </Dialog.Trigger>
                  <Dialog.Content className="absolute bottom-full left-0 z-30 mb-2 w-72 max-w-[calc(100vw-3rem)] rounded-xl border border-border bg-popover p-3 text-sm text-popover-foreground shadow-elevated outline-none">
                    <div className="flex items-center justify-between gap-2">
                      <Dialog.Title className="font-medium">{translate("Attachment limits")}</Dialog.Title>
                      <Dialog.Close asChild>
                        <Button type="button" variant="ghost" size="icon" className="size-11" aria-label={translate("Close attachment limits")}>
                          <X className="size-4" aria-hidden />
                        </Button>
                      </Dialog.Close>
                    </div>
                    <Dialog.Description className="mt-1 select-text leading-relaxed">
                      {uploadPolicy.isSuccess
                        ? translate("Images (by filename): up to {images}; other files: up to {files}.", { images: formatUploadLimit(uploadPolicy.data.chat_image_max_bytes, locale), files: formatUploadLimit(uploadPolicy.data.chat_file_max_bytes, locale) })
                      : uploadPolicy.isError ? translate("Upload limits must be confirmed before uploading.") : translate("Loading upload limits…")}
                    </Dialog.Description>
                  </Dialog.Content>
                </Dialog.Root>
              </div>
              <Button type="submit" disabled={blocked || queueTaken || sending || socketStopped || (!draft.trim() && !staged)}>
                {blocked || sending ? <Loader2 className="size-4 animate-spin motion-reduce:animate-none" aria-hidden /> : <Send className="size-4" aria-hidden />}
                {translate("Send")}</Button>
            </div></>}
          />
          <div id="chat-upload-policy" className={uploadPolicy.isSuccess ? 'sr-only' : 'mt-2 text-xs text-muted-foreground'}>
            {uploadPolicy.isError ? <div className="space-y-2">
              <RequestErrorToast error={uploadPolicy.error} message="Could not load upload limits. Uploading is unavailable." />
              <Button type="button" size="sm" variant="outline" className="h-11" disabled={uploadPolicy.isFetching}
                onClick={() => { if (isCurrent()) void uploadPolicy.refetch() }}>{translate("Retry upload limits")}</Button>
            </div> : <p role="status">{uploadPolicy.isSuccess
              ? translate("Images (by filename): up to {images}; other files: up to {files}.", { images: formatUploadLimit(uploadPolicy.data.chat_image_max_bytes, locale), files: formatUploadLimit(uploadPolicy.data.chat_file_max_bytes, locale) })
              : translate("Loading upload limits…")}</p>}
          </div>
        </form> : null}
      </section>
  )
}
