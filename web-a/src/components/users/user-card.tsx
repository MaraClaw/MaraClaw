import { useRef, type ReactNode } from 'react'
import { Link } from 'react-router-dom'

import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { roleLabel, type AdminUser } from '@/lib/users-api'
import { useTranslation } from '@/hooks/use-translation'

export function UserCard({
  row,
  canToggle,
  pending,
  onToggle,
  onOpen,
  children,
}: {
  readonly row: AdminUser
  readonly canToggle: boolean
  readonly pending: boolean
  readonly onToggle: () => void
  /** Called with the card's offset from the viewport top as the user detail opens, to restore it on return. */
  readonly onOpen: (offset: number) => void
  readonly children?: ReactNode
}) {
  const { t, owned, number } = useTranslation()
  const card = useRef<HTMLDivElement>(null)
  return (
    <Card ref={card} data-user-anchor={row.id} className="relative transition-colors hover:bg-muted/40">
      <Link
        to={`/users/${row.id}`}
        aria-label={t('Open {name}', { name: row.display_name || row.email || t('user') })}
        className="absolute inset-0 z-10 rounded-[inherit] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
        onClick={() => onOpen(card.current?.getBoundingClientRect().top ?? 0)}
      />
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="flex min-w-0 flex-1 basis-56 items-start gap-3 [overflow-wrap:anywhere]">
          <Avatar name={row.display_name || row.email || ''} src={row.avatar_url} kind="person" size="md" />
          <div className="min-w-0">
            <CardTitle>{row.display_name || row.email || t('User')}</CardTitle>
            <CardDescription>{row.email || t('No email')}</CardDescription>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="secondary">{owned(roleLabel(row.role))}</Badge>
          {row.is_genesis ? <Badge variant="soft">{t('Genesis')}</Badge> : null}
          <Badge variant={row.is_active ? 'success' : 'destructive'}>
            {t(row.is_active ? 'Active' : 'Inactive')}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="flex flex-wrap items-center gap-3">
        <span className="text-sm text-muted-foreground">{t('{count} agents', { count: number(row.agents_count) })}</span>
        {canToggle ? (
          <Button
            variant="ghost"
            size="sm"
            className="relative z-20"
            disabled={pending}
            onClick={onToggle}
            aria-label={t(row.is_active ? 'Deactivate {name}' : 'Activate {name}', { name: row.display_name || row.email || t('user') })}
          >
            {t(row.is_active ? 'Deactivate' : 'Activate')}
          </Button>
        ) : null}
        {children}
      </CardContent>
    </Card>
  )
}
