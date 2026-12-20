import type { FieldError, UseFormRegisterReturn } from 'react-hook-form'

import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useTranslation } from '@/hooks/use-translation'
import type { MessageKey } from '@/lib/translations'

export const boardNameTaken = 'A board with this name already exists. Choose another name.' satisfies MessageKey

export function BoardNameField({ id, label, registration, error, disabled, pending, describedBy }: {
  readonly id: string
  readonly label: string
  readonly registration: UseFormRegisterReturn
  readonly error: FieldError | undefined
  readonly disabled?: boolean
  /** A request is running: the value stays put, and the field keeps focus so a refusal can return to it. */
  readonly pending: boolean
  readonly describedBy?: string
}) {
  const { owned } = useTranslation()
  const errorId = `${id}-name-error`
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <Label htmlFor={`${id}-name`}>{label}</Label>
      <Input
        id={`${id}-name`} type="text" autoComplete="off" required disabled={disabled} readOnly={pending}
        aria-invalid={Boolean(error)} aria-describedby={[describedBy, error ? errorId : undefined].filter(Boolean).join(' ') || undefined}
        {...registration}
      />
      {error ? <p id={errorId} role="alert" className="text-sm text-destructive">{owned(error.message)}</p> : null}
    </div>
  )
}
