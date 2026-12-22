import { useState } from 'react'

import { apiUrl } from '@/lib/api'
import { avatarPath } from '@/lib/avatar-path'
import { personInitials } from '@/lib/person-initials'
import { cn } from '@/lib/utils'

export type AvatarKind = 'person' | 'agent'

const sizes = {
  sm: { pixels: 28, box: 'size-7 text-[0.65rem]', agent: 'rounded-lg' },
  md: { pixels: 40, box: 'size-10 text-sm', agent: 'rounded-xl' },
  lg: { pixels: 80, box: 'size-20 text-2xl', agent: 'rounded-2xl' },
} as const

/**
 * The picture of a person (a circle) or an agent (a rounded square), or initials when there is none or it does not load.
 * Decorative: the name is always written beside it.
 */
export function Avatar({ name, src, kind, size = 'sm', className }: {
  readonly name: string
  readonly src: string | null | undefined
  readonly kind: AvatarKind
  readonly size?: keyof typeof sizes
  readonly className?: string
}) {
  const [failedPath, setFailedPath] = useState<string | null>(null)
  const path = avatarPath(src)
  const { pixels, box, agent } = sizes[size]
  const frame = cn('shrink-0 bg-muted', kind === 'agent' ? agent : 'rounded-full', box, className)
  if (path !== null && path !== failedPath) {
    return (
      <img
        src={apiUrl(path)} alt="" aria-hidden width={pixels} height={pixels} loading="lazy" decoding="async" draggable={false}
        onError={() => { setFailedPath(path) }}
        className={cn('object-cover outline outline-1 -outline-offset-1 outline-black/10 dark:outline-white/10', frame)}
      />
    )
  }
  return (
    <span aria-hidden className={cn('inline-flex items-center justify-center font-medium text-muted-foreground', frame)}>
      {personInitials(name)}
    </span>
  )
}
