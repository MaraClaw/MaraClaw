import { Loader2 } from 'lucide-react'
import type { ReactNode } from 'react'
import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { userFacingRequestError } from '@/lib/http'
import { RequestErrorToast } from '@/components/request-error-toast'

export function PersonCardList({ loading, error, count, empty, errorFallback, children }: {
  readonly loading: boolean
  readonly error: unknown
  readonly count: number
  readonly empty: string
  readonly errorFallback: string
  readonly children: ReactNode
}) {
  if (loading) {
    return (
      <div className="flex h-24 items-center justify-center text-muted-foreground">
        <Loader2 className="size-4 animate-spin" />
      </div>
    )
  }
  if (error) {
    return (
      <RequestErrorToast error={error} message={userFacingRequestError(error, errorFallback)} />
    )
  }
  if (count === 0) return <p className="text-sm text-muted-foreground">{empty}</p>
  return <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">{children}</div>
}

export function PersonCard({ name, avatarUrl, description, badge, detail }: {
  readonly name: string
  readonly avatarUrl?: string | null
  readonly description?: string | null
  readonly badge: string
  readonly detail?: string | null
}) {
  return (
    <Card className="h-full min-w-0 transition-colors hover:bg-muted/40">
      <CardHeader className="flex flex-row items-start justify-between gap-3">
        <div className="min-w-0">
          <CardTitle className="flex min-w-0 items-center gap-2.5">
            <Avatar name={name} src={avatarUrl} kind="person" />
            <span className="min-w-0 wrap-break-word">{name}</span>
          </CardTitle>
          {description ? <CardDescription className="wrap-break-word">{description}</CardDescription> : null}
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          <Badge variant="secondary">{badge}</Badge>
        </div>
      </CardHeader>
      {detail ? (
        <CardContent className="flex flex-wrap items-center gap-3">
          <span className="text-sm text-muted-foreground">{detail}</span>
        </CardContent>
      ) : null}
    </Card>
  )
}
