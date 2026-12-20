import { Badge } from '@/components/ui/badge'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardAccess } from '@/lib/boards-api'

/** What the person is on a board: the organization admin who reaches every board, a board admin or a plain member. */
export function BoardRoleBadge({ access }: { readonly access: BoardAccess }) {
  const { t } = useTranslation()
  if (access === 'org_admin') return <Badge variant="soft">{t('Organization admin')}</Badge>
  if (access === 'board_admin') return <Badge variant="soft">{t('Board admin')}</Badge>
  return <Badge variant="secondary">{t('Board member')}</Badge>
}
