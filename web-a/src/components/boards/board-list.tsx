import { useRef } from 'react'

import { BoardRow } from '@/components/boards/board-row'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardOut } from '@/lib/boards-api'

export function BoardList({ tenant, boards, used, limit }: {
  readonly tenant: string | null
  readonly boards: readonly BoardOut[]
  readonly used: number
  readonly limit: number
}) {
  const { t, number } = useTranslation()
  const heading = useRef<HTMLHeadingElement>(null)
  return (
    <Card>
      <CardHeader className="flex-row flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h2 ref={heading} tabIndex={-1} className="font-display text-lg font-semibold focus-visible:outline-2 focus-visible:outline-ring">{t('Your boards')}</h2>
        <p className="text-sm tabular-nums text-muted-foreground">{t('{used} of {limit} boards', { used: number(used), limit: number(limit) })}</p>
      </CardHeader>
      <CardContent>
        {boards.length === 0 ? <p className="text-sm text-muted-foreground">{t('No boards yet. Name a board above to create the first one.')}</p> : (
          <ul className="divide-y divide-border">
            {boards.map((board) => <BoardRow key={board.id} board={board} tenant={tenant} onRemoved={() => heading.current?.focus()} />)}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}
