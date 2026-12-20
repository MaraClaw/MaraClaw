import { Button } from '@/components/ui/button'
import { useTranslation } from '@/hooks/use-translation'
import { boardFailureMessage, type BoardAction } from '@/lib/boards-messages'

/** A failed read, in the person's language, with a way to try again. */
export function BoardRequestFailure({ error, action, retrying = false, onRetry }: {
  readonly error: unknown
  readonly action: BoardAction
  readonly retrying?: boolean
  readonly onRetry?: () => void
}) {
  const { t: translate } = useTranslation()
  return (
    <div role="alert" className="space-y-3 text-sm">
      <p className="wrap-break-word">{boardFailureMessage(error, action, translate)}</p>
      {onRetry ? <Button variant="outline" className="h-11" disabled={retrying} onClick={onRetry}>{translate('Retry')}</Button> : null}
    </div>
  )
}
