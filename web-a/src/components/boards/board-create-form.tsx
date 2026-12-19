import { zodResolver } from '@hookform/resolvers/zod'
import { useQueryClient } from '@tanstack/react-query'
import { useId, useLayoutEffect, useRef, useState } from 'react'
import { useForm } from 'react-hook-form'

import { BoardNameField, boardNameTaken } from '@/components/boards/board-name-field'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { createBoardOptions } from '@/hooks/board-options'
import { useSessionCurrent } from '@/hooks/use-auth'
import { useSessionMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { boardFailure, boardNameFormSchema, type BoardNameDraft } from '@/lib/boards-api'

const handledRefusals: readonly string[] = ['board_name_taken', 'board_limit_reached', 'boards_disabled']

export function BoardCreateForm({ tenant, used, limit }: { readonly tenant: string | null; readonly used: number; readonly limit: number }) {
  const { t, number } = useTranslation()
  const id = useId()
  const current = useSessionCurrent()
  const feedback = useRef<HTMLParagraphElement>(null)
  const [created, setCreated] = useState<{ readonly name: string } | null>(null)
  const [refusedLimit, setRefusedLimit] = useState<number | null>(null)
  const form = useForm<BoardNameDraft>({ resolver: zodResolver(boardNameFormSchema), defaultValues: { name: '' } })
  const create = useSessionMutation(createBoardOptions(useQueryClient(), tenant))
  const full = used >= limit
  const reachedLimit = full ? limit : refusedLimit
  const limitId = `${id}-limit`
  useLayoutEffect(() => { if (created) feedback.current?.focus() }, [created])

  return (
    <Card>
      <CardHeader><h2 className="font-display text-lg font-semibold">{t('Create a board')}</h2></CardHeader>
      <CardContent>
        <form noValidate className="flex max-w-xl flex-col gap-4" onSubmit={form.handleSubmit(({ name }) => {
          if (full || create.isPending || !current()) return
          setCreated(null)
          setRefusedLimit(null)
          create.mutate(name, {
            onSuccess: (board) => {
              if (!current()) return
              form.reset()
              setCreated({ name: board.name })
            },
            onError: (error) => {
              if (!current()) return
              const failure = boardFailure(error)
              if (failure.code === 'board_limit_reached') setRefusedLimit(failure.limit)
              if (failure.code === 'board_name_taken') {
                form.setError('name', { type: 'server', message: boardNameTaken })
                form.setFocus('name')
              }
            },
          })
        })}>
          <BoardNameField
            id={id} label={t('Board name')} registration={form.register('name')} error={form.formState.errors.name}
            disabled={full} pending={create.isPending} describedBy={reachedLimit === null ? undefined : limitId}
          />
          {reachedLimit === null ? null : (
            <p id={limitId} className="text-sm text-muted-foreground">
              {t('Your organization has reached its limit of {limit} boards. Delete a board to add another.', { limit: number(reachedLimit) })}
            </p>
          )}
          <Button type="submit" disabled={full || create.isPending} aria-describedby={reachedLimit === null ? undefined : limitId} className="min-h-11 self-start motion-reduce:transition-none">
            {t(create.isPending ? 'Creating…' : 'Create board')}
          </Button>
          <p ref={feedback} tabIndex={-1} role="status" className="text-sm empty:hidden focus-visible:outline-2 focus-visible:outline-ring">
            {created ? t('“{name}” created.', { name: created.name }) : null}
          </p>
          {create.isError && !handledRefusals.includes(boardFailure(create.error).code)
            ? <ErrorToast error={create.error} message={t('Could not create the board. Try again.')} /> : null}
        </form>
      </CardContent>
    </Card>
  )
}
