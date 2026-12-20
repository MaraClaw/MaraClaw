import { Card, CardContent } from '@/components/ui/card'
import { useTranslation } from '@/hooks/use-translation'

/** What the Boards screens show while the platform has boards turned off for the organization. */
export function BoardsTurnedOff() {
  const { t } = useTranslation()
  return (
    <Card>
      <CardContent>
        <p>{t('Boards are turned off for your organization. Ask a platform administrator to turn them on.')}</p>
      </CardContent>
    </Card>
  )
}
