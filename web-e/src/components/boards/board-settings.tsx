import { Settings2 } from 'lucide-react'
import { useId, useRef, useState, type KeyboardEvent } from 'react'

import { BoardColumnsSettings } from '@/components/boards/board-columns-settings'
import { keepSheetOpenInForm } from '@/components/boards/escape-cancels'
import { BoardMemberCandidates } from '@/components/boards/board-member-candidates'
import { BoardMembers } from '@/components/boards/board-members'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle, SheetTrigger } from '@/components/ui/sheet'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardOut } from '@/lib/boards-api'
import { cn } from '@/lib/utils'

const sections = ['members', 'add', 'columns'] as const
type Section = (typeof sections)[number]

/** The board's people and columns, for organization admins and board admins. */
export function BoardSettings({ board }: { readonly board: BoardOut }) {
  const { t: translate } = useTranslation()
  return (
    <Sheet>
      <SheetTrigger asChild>
        <Button variant="outline" className="h-11"><Settings2 aria-hidden />{translate('Board settings')}</Button>
      </SheetTrigger>
      <SheetContent className="w-full gap-0 sm:max-w-xl" onEscapeKeyDown={keepSheetOpenInForm}>
        <SheetHeader className="pe-14 pb-4">
          <SheetTitle>{translate('Board settings')}</SheetTitle>
          <SheetDescription className="wrap-break-word">{translate('Manage who is on “{name}” and how its columns are arranged.', { name: board.name })}</SheetDescription>
        </SheetHeader>
        <SettingsSections board={board} />
      </SheetContent>
    </Sheet>
  )
}

function SettingsSections({ board }: { readonly board: BoardOut }) {
  const { t: translate } = useTranslation()
  const [selected, setSelected] = useState<Section>('members')
  const tabs = useRef<Partial<Record<Section, HTMLButtonElement | null>>>({})
  const prefix = useId()
  const labels = { members: translate('Members'), add: translate('Add people'), columns: translate('Columns') } satisfies Record<Section, string>

  function navigate(event: KeyboardEvent) {
    const index = sections.indexOf(selected)
    const next = event.key === 'ArrowRight' ? sections[(index + 1) % sections.length]
      : event.key === 'ArrowLeft' ? sections[(index + sections.length - 1) % sections.length]
      : event.key === 'Home' ? sections[0]
      : event.key === 'End' ? sections[sections.length - 1]
      : undefined
    if (next === undefined) return
    event.preventDefault()
    setSelected(next)
    tabs.current[next]?.focus()
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col px-6 pb-6">
      <div role="tablist" aria-label={translate('Board settings')} onKeyDown={navigate} className="flex w-full gap-1 rounded-xl bg-muted p-1">
        {sections.map((section) => (
          <button
            key={section} ref={(node) => { tabs.current[section] = node }} type="button" role="tab"
            id={`${prefix}-tab-${section}`} aria-controls={`${prefix}-panel-${section}`}
            aria-selected={selected === section} tabIndex={selected === section ? 0 : -1}
            onClick={() => setSelected(section)}
            className={cn(
              'min-h-11 flex-1 rounded-lg px-2 text-sm font-medium text-muted-foreground outline-none transition-colors',
              'hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background motion-reduce:transition-none',
              selected === section && 'bg-card text-foreground shadow-sm',
            )}
          >{labels[section]}</button>
        ))}
      </div>
      <div role="tabpanel" id={`${prefix}-panel-${selected}`} aria-labelledby={`${prefix}-tab-${selected}`} className="min-h-0 flex-1 overflow-y-auto pt-4">
        {selected === 'members' ? <BoardMembers board={board} /> : null}
        {selected === 'add' ? <BoardMemberCandidates board={board} /> : null}
        {selected === 'columns' ? <BoardColumnsSettings board={board} /> : null}
      </div>
    </div>
  )
}
