import { BoardCreateForm } from '@/components/boards/board-create-form'
import { BoardList } from '@/components/boards/board-list'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { ErrorToast } from '@/components/error-toast'
import { useAuth } from '@/hooks/use-auth'
import { useBoardsStatus } from '@/hooks/use-boards'
import { useTranslation } from '@/hooks/use-translation'
import { boardFailure } from '@/lib/boards-api'

function BoardsContent({ tenant }: { readonly tenant: string | null }) {
  const { t } = useTranslation()
  const status = useBoardsStatus()
  const boards = status.data
  if (boards?.enabled === false || boardFailure(status.error).code === 'boards_disabled') {
    return (
      <Card>
        <CardContent>
          <p>{t('Boards are turned off for your organization. Ask a platform administrator to turn them on.')}</p>
        </CardContent>
      </Card>
    )
  }
  if (boards === undefined) {
    return status.isError ? (
      <div className="flex flex-col items-start gap-3">
        <ErrorToast error={status.error} message={t('Could not load boards. Try again.')} />
        <Button type="button" variant="outline" disabled={status.isFetching} onClick={() => { void status.refetch() }}>{t('Retry')}</Button>
      </div>
    ) : <p role="status" className="text-sm text-muted-foreground">{t('Loading boards…')}</p>
  }
  return (
    <>
      <BoardCreateForm tenant={tenant} used={boards.used} limit={boards.limit} />
      <BoardList tenant={tenant} boards={boards.items} used={boards.used} limit={boards.limit} />
    </>
  )
}

export function BoardsPage() {
  const { t } = useTranslation()
  const { user } = useAuth()
  const tenant = user?.tenant_id ?? null
  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-6 [overflow-wrap:anywhere]">
      <header className="flex flex-col gap-2">
        <h1 className="font-display text-2xl font-semibold tracking-tight">{t('Boards')}</h1>
        <p className="text-muted-foreground">{t('Create boards for your organization and choose who runs each one.')}</p>
      </header>
      <BoardsContent key={tenant} tenant={tenant} />
    </div>
  )
}
