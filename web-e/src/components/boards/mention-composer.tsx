import { keepPreviousData } from '@tanstack/react-query'
import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type SyntheticEvent } from 'react'

import { useBoardView } from '@/components/boards/board-view-context'
import { escapeCancelsMark } from '@/components/boards/escape-cancels'
import { Avatar } from '@/components/ui/avatar'
import { Textarea } from '@/components/ui/textarea'
import { useQuery } from '@/hooks/session-workspace'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'
import { findMentionTrigger, insertMention, type MentionRef, type MentionTrigger } from '@/lib/board-mentions'
import type { MentionCandidateOut } from '@/lib/board-tickets-api'
import { mentionCandidatesOptions } from '@/lib/board-tickets-query'
import { boardFailureMessage } from '@/lib/boards-messages'
import { cn } from '@/lib/utils'

type Props = {
  readonly id: string
  readonly value: string
  /** The people picked so far; the owner prunes them against the text when it sends. */
  readonly refs: readonly MentionRef[]
  readonly onChange: (value: string, refs: readonly MentionRef[]) => void
  readonly maxLength: number
  readonly ariaLabel?: string
  readonly placeholder?: string
  readonly className?: string
  readonly disabled?: boolean
  readonly autoFocus?: boolean
}

// An input method (Vietnamese Telex, Japanese, ...) owns Enter and the arrows while it composes.
const composingKey = (event: KeyboardEvent) => event.nativeEvent.isComposing || event.keyCode === 229

/**
 * A text box that suggests people and agents: an `@` at the start of a word opens a list, fed by the board's mention
 * search, that the arrow keys, Enter and Tab work. A hand-built ARIA combobox: focus stays in the text, and the
 * highlighted option is named by `aria-activedescendant`. Choosing one writes `@label ` into the text.
 */
export function MentionComposer({ id, value, refs, onChange, maxLength, ariaLabel, placeholder, className, disabled, autoFocus }: Props) {
  const { t: translate } = useTranslation()
  const view = useBoardView()
  const area = useRef<HTMLTextAreaElement>(null)
  const composing = useRef(false)
  const caretAfter = useRef<number | null>(null)
  const listId = useId()
  const [trigger, setTrigger] = useState<MentionTrigger | null>(null)
  const [dismissed, setDismissed] = useState<number | null>(null)
  const [active, setActive] = useState(0)
  const search = useDebouncedValue(trigger?.query ?? '')
  const open = trigger !== null && dismissed !== trigger.start
  const found = useQuery({ ...mentionCandidatesOptions(view.tenant, view.boardId, 'all', search, open), placeholderData: keepPreviousData })
  const items = open ? (found.data?.items ?? []) : []
  // Placeholder data or a search that lags the typed text is a list for older text: it may be shown, never picked from.
  const settled = search === (trigger?.query ?? '') && !found.isPlaceholderData
  const expanded = items.length > 0
  const activeIndex = expanded ? Math.min(active, items.length - 1) : -1

  useEffect(() => { if (autoFocus) area.current?.focus() }, [autoFocus])

  useLayoutEffect(() => {
    if (caretAfter.current === null) return
    area.current?.setSelectionRange(caretAfter.current, caretAfter.current)
    caretAfter.current = null
  }, [value])

  useEffect(() => {
    if (activeIndex >= 0) document.getElementById(`${listId}-${activeIndex}`)?.scrollIntoView({ block: 'nearest' })
  }, [activeIndex, listId])

  function track(text: string, caret: number) {
    const next = findMentionTrigger(text, caret)
    if (next === null || next.start !== trigger?.start) setDismissed(null)
    if (next?.query !== trigger?.query) setActive(0)
    setTrigger(next)
  }

  function choose(candidate: MentionCandidateOut) {
    if (trigger === null || area.current === null) return
    const next = insertMention(value, trigger, area.current.selectionStart, candidate.label)
    if (next.text.length > maxLength) return
    const ref: MentionRef = { kind: candidate.kind, id: candidate.id, label: candidate.label }
    const known = refs.some((entry) => entry.kind === ref.kind && entry.id === ref.id && entry.label === ref.label)
    caretAfter.current = next.caret
    onChange(next.text, known ? refs : [...refs, ref])
    setTrigger(null)
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (!open || composing.current || composingKey(event)) return
    const chosen = items[activeIndex]
    switch (event.key) {
      case 'ArrowDown':
        if (expanded) { event.preventDefault(); setActive((activeIndex + 1) % items.length) }
        break
      case 'ArrowUp':
        if (expanded) { event.preventDefault(); setActive((activeIndex - 1 + items.length) % items.length) }
        break
      case 'Enter':
      case 'Tab':
        if (chosen !== undefined) { event.preventDefault(); if (settled) choose(chosen) }
        break
      case 'Escape':
        event.preventDefault()
        if (trigger !== null) setDismissed(trigger.start)
        break
      default:
    }
  }

  function onSelect(event: SyntheticEvent<HTMLTextAreaElement>) {
    const { value: text, selectionStart, selectionEnd } = event.currentTarget
    if (selectionStart === selectionEnd) track(text, selectionStart)
    else setTrigger(null)
  }

  const status = !open ? '' : expanded
    ? (!settled ? translate('Searching…') : items.length === 1 ? translate('{count} person or agent found', { count: 1 }) : translate('{count} people and agents found', { count: items.length }))
    : found.isError ? boardFailureMessage(found.error, 'search-people', translate)
    : found.isFetching || found.isPending ? translate('Searching…') : translate('No people or agents match')

  return (
    <div className="relative" {...(open ? escapeCancelsMark : {})}>
      <Textarea
        ref={area} id={id} value={value} maxLength={maxLength} disabled={disabled} placeholder={placeholder}
        role="combobox" aria-expanded={expanded} aria-controls={listId} aria-autocomplete="list"
        aria-activedescendant={activeIndex >= 0 ? `${listId}-${activeIndex}` : undefined} {...(ariaLabel === undefined ? {} : { 'aria-label': ariaLabel })}
        className={className}
        onChange={(event) => { onChange(event.target.value, refs); track(event.target.value, event.target.selectionStart) }}
        onSelect={onSelect} onKeyDown={onKeyDown} onBlur={() => setTrigger(null)}
        onCompositionStart={() => { composing.current = true }} onCompositionEnd={() => { composing.current = false }}
      />
      <ul
        id={listId} role="listbox" hidden={!expanded} aria-label={translate('People and agents')}
        className="absolute inset-x-0 z-20 mt-1 max-h-60 overflow-auto rounded-xl border border-border bg-popover p-1 text-popover-foreground shadow-lg"
      >
        {items.map((candidate, index) => (
          <li
            key={`${candidate.kind}:${candidate.id}`} id={`${listId}-${index}`} role="option" aria-selected={index === activeIndex}
            onPointerDown={(event) => event.preventDefault()} onClick={() => choose(candidate)}
            className="flex min-h-11 cursor-pointer items-center gap-2 rounded-lg px-2 text-sm aria-selected:bg-muted"
          >
            <Avatar name={candidate.label} src={candidate.avatar_url} kind={candidate.kind === 'agent' ? 'agent' : 'person'} />
            <span className="min-w-0 flex-1 wrap-break-word">{candidate.label}</span>
            {candidate.kind === 'agent' ? <span className="shrink-0 text-xs text-muted-foreground">{translate('Agent')}</span> : null}
          </li>
        ))}
      </ul>
      <p role="status" className={cn(expanded || status === '' ? 'sr-only' : 'mt-1 text-sm text-muted-foreground')}>{status}</p>
    </div>
  )
}
