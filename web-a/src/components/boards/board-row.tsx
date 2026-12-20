import { Link } from 'react-router-dom'

import { BoardAdminsDialog } from '@/components/boards/board-admins-dialog'
import { BoardDeleteDialog } from '@/components/boards/board-delete-dialog'
import { BoardRenameDialog } from '@/components/boards/board-rename-dialog'
import { Button } from '@/components/ui/button'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardOut } from '@/lib/boards-api'
import type { PlainMessageKey } from '@/lib/translations'

const roleLabels: Readonly<Record<'org_admin' | 'board_admin' | 'board_member', PlainMessageKey>> = {
  org_admin: 'Organization admin', board_admin: 'Board admin', board_member: 'Board member',
}

export function BoardRow({ board, tenant, onRemoved }: { readonly board: BoardOut; readonly tenant: string | null; readonly onRemoved: () => void }) {
  const { t, date } = useTranslation()
  return (
    <li className="flex flex-col gap-3 py-4 first:pt-0 last:pb-0 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <p className="font-medium">{board.name}</p>
        <p className="flex flex-wrap gap-x-3 text-sm text-muted-foreground">
          <span>{t(roleLabels[board.role])}</span>
          <span>{t('Created {date}', { date: date(board.created_at, { dateStyle: 'medium' }) })}</span>
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button asChild variant="outline">
          <Link to={`/boards/${board.id}`} aria-label={t('Open {name}', { name: board.name })}>{t('Open')}</Link>
        </Button>
        <BoardRenameDialog board={board} tenant={tenant} />
        <BoardAdminsDialog board={board} tenant={tenant} />
        <BoardDeleteDialog board={board} tenant={tenant} onRemoved={onRemoved} />
      </div>
    </li>
  )
}
