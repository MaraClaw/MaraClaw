import { Badge } from '@/components/ui/badge'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardAccess } from '@/lib/boards-api'

/** What the person is on a board: the organization admin who reaches every board, a board admin or a plain member. */
export function BoardRoleBadge({ access }: { readonly access: BoardAccess }) {
  const { t: translate } = useTranslation()
  if (access === 'org_admin') return <Badge variant="soft">{translate('Organization admin')}</Badge>
  if (access === 'board_admin') return <Badge variant="soft">{translate('Board admin')}</Badge>
  return <Badge variant="secondary">{translate('Board member')}</Badge>
}
