import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { AvatarEditor } from '@/components/avatar-editor'
import { BuiltinAvatarPicker } from '@/components/builtin-avatar-picker'
import { admissionKeys } from '@/hooks/admission-options'
import { agentDeletionKeys } from '@/hooks/agent-deletion-options'
import { clawbookKeys } from '@/hooks/clawbook-options'
import { useAuth } from '@/hooks/use-auth'
import { useSessionMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { UserAvatarValues, type AvatarOut, type UserAvatar } from '@/lib/engine-contracts.generated'
import { requestFailureMessage } from '@/lib/error-toast'
import { ApiError } from '@/lib/http'
import { translate } from '@/lib/i18n'
import type { PlainMessageKey } from '@/lib/translations'

/** What a person shows next: an image to upload, one of the engine's drawings, or null for the drawing they started with. */
export type PersonAvatar = Blob | UserAvatar | null

// Every read that shows a person. The address of a replaced image stops answering, so a cached copy would lose the picture.
const personReads = [
  ['admin-user'], ['admin-users'], ['admin-platform-admins'], ['admin-companies'], ['admin-boards'],
  ['admin-audit-page'], ['admin-broadcast-history'], admissionKeys.all, agentDeletionKeys.all, clawbookKeys.all,
] as const

const avatarNames = {
  sun: 'Sun', moon: 'Moon', star: 'Star', cloud: 'Cloud', rainbow: 'Rainbow',
  mountain: 'Mountain', wave: 'Wave', tree: 'Tree', cactus: 'Cactus', flower: 'Flower',
  mushroom: 'Mushroom', strawberry: 'Strawberry', avocado: 'Avocado', pineapple: 'Pineapple', teacup: 'Teacup',
  balloon: 'Balloon', rocket: 'Rocket', planet: 'Planet', lighthouse: 'Lighthouse', snowman: 'Snowman',
} as const satisfies Record<UserAvatar, PlainMessageKey>

/**
 * A person's picture with the controls to change it. A change refreshes the reads on screen (and the signed-in user when
 * it is their `own`) before the editor hears that it worked.
 */
export function PersonAvatarEditor({ name, src, own, store }: {
  readonly name: string
  readonly src: string | null | undefined
  readonly own: boolean
  readonly store: (avatar: PersonAvatar) => Promise<AvatarOut>
}) {
  const { t, locale } = useTranslation()
  const { refreshUser } = useAuth()
  const client = useQueryClient()
  const change = useSessionMutation({
    mutationFn: store,
    retry: false,
    gcTime: 0,
    onSuccess: (_, avatar) => {
      toast.success(t(avatar === null ? 'Image removed' : 'Image saved'))
      return Promise.all([
        ...(own ? [refreshUser()] : []),
        ...personReads.map((queryKey) => client.invalidateQueries({ queryKey })),
      ])
    },
    onError: (error, avatar) => {
      const fallback = t(avatar === null ? 'Unable to remove the image. Try again.' : 'Unable to save the image. Try again.')
      const failure = requestFailureMessage(error, error instanceof ApiError ? error.message : fallback)
      toast.error(typeof failure === 'string' ? failure : translate(locale, failure.key, failure.values))
    },
  })
  const stored = (avatar: PersonAvatar) => change.mutateAsync(avatar).then(() => true, () => false)
  return (
    <AvatarEditor name={name} src={src} kind="person" onSave={stored} onRemove={() => stored(null)}>
      <BuiltinAvatarPicker kind="person" avatars={UserAvatarValues} nameOf={(avatar) => t(avatarNames[avatar])} src={src} onChoose={stored} />
    </AvatarEditor>
  )
}
