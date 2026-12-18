import { zodResolver } from '@hookform/resolvers/zod'
import { Loader2 } from 'lucide-react'
import { useId } from 'react'
import { useForm } from 'react-hook-form'
import { toast } from 'sonner'
import { z } from 'zod'

import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useSessionCurrent } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { ApiError } from '@/lib/http'
import { DepartmentCard } from '@/pages/users-department-card'
import { DepartmentPager } from '@/pages/users-department-pager'
import { useCreateDepartment, type DepartmentPages } from '@/pages/users-department-queries'

const schema = z.object({
  name: z.string().trim().min(1, 'Enter a department name').max(100, 'Use 100 characters or fewer'),
  description: z.string(),
})

type FormValues = z.infer<typeof schema>

export function DepartmentDirectory({ tenantId, directory }: { readonly tenantId: string; readonly directory: DepartmentPages }) {
  const { t, owned } = useTranslation()
  const formId = useId()
  const isCurrent = useSessionCurrent()
  const create = useCreateDepartment()
  const { input, setInput, search, page, pageNumber } = directory
  const items = page.data?.items ?? []
  const {
    register,
    handleSubmit,
    reset,
    setFocus,
    clearErrors,
    formState: { errors },
  } = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: { name: '', description: '' },
  })

  function onCreate(values: FormValues) {
    clearErrors()
    create.mutate({ tenantId, ...values }, {
      onSuccess: (created) => {
        if (!isCurrent()) return
        reset()
        toast.success(t('Created department “{name}”', { name: created.name }))
      },
      onError: (error) => {
        if (!isCurrent()) return
        const duplicate = error instanceof ApiError && error.status === 409
        const message = duplicate
          ? t('A department with this name already exists. Use a different name.')
          : error instanceof ApiError ? error.message : t('Could not create department. Check your connection and try again.')
        toast.error(message)
      },
    })
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t('Departments')}</CardTitle>
        <CardDescription>
          {t('Create org departments for this company, then assign members below. Each person can belong to multiple departments.')}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <form
          className="space-y-2"
          onSubmit={handleSubmit(onCreate)}
          noValidate
          aria-busy={create.isPending}
        >
          <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="grid min-w-0 flex-1 gap-1.5">
              <Label htmlFor={`${formId}-name`}>{t('Department name')}</Label>
              <Input
                id={`${formId}-name`}
                autoComplete="off"
                required
                maxLength={100}
                disabled={create.isPending}
                aria-invalid={errors.name ? true : undefined}
                aria-describedby={errors.name ? `${formId}-name-error` : `${formId}-name-hint`}
                {...register('name')}
              />
            </div>
            <Button type="submit" disabled={create.isPending}>
              {create.isPending ? <Loader2 className="size-4 animate-spin motion-reduce:animate-none" aria-hidden /> : null}
              {t('Create department')}
            </Button>
          </div>
          <p id={`${formId}-name-hint`} className="text-xs text-muted-foreground">
            {t('Up to 100 characters.')}
          </p>
          {errors.name ? (
            <p id={`${formId}-name-error`} className="text-xs text-destructive">{owned(errors.name.message)}</p>
          ) : null}
          <div className="grid min-w-0 gap-1.5">
            <Label htmlFor={`${formId}-description`}>{t('Description (optional)')}</Label>
            <textarea id={`${formId}-description`} rows={3} disabled={create.isPending}
              className="w-full min-w-0 resize-y rounded-xl border border-input bg-card px-3.5 py-2 text-base text-foreground shadow-sm outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/35 disabled:opacity-50 sm:text-sm"
              {...register('description')} />
          </div>
          <p role="status" className={create.isPending ? 'text-xs text-muted-foreground' : 'sr-only'}>
            {create.isPending ? t('Creating department…') : ''}
          </p>
        </form>
        <div className="grid min-w-0 gap-1.5">
          <Label htmlFor={`${formId}-search`}>{t('Search departments')}</Label>
          <Input id={`${formId}-search`} type="search" autoComplete="off" maxLength={100} value={input} onChange={(event) => setInput(event.target.value)} />
        </div>
        {page.isLoading ? <p className="text-sm text-muted-foreground" role="status">{t('Loading departments…')}</p> : null}
        {page.error ? (
          <div className="flex flex-wrap items-center gap-2">
            <ErrorToast error={page.error} message={page.error instanceof ApiError ? page.error.message : t('Failed to load departments')} />
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={page.isFetching}
              onClick={() => void page.refetch()}
            >
              {t('Retry')}
            </Button>
          </div>
        ) : null}
        {page.isSuccess && items.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {pageNumber > 1 ? t('No departments on this page. Use Previous to return to earlier results.')
              : search ? t('No departments match “{search}”.', { search })
                : t('No departments yet. Create one to start grouping members.')}
          </p>
        ) : null}
        {items.length ? (
          <ul className="grid items-start gap-3 sm:grid-cols-2" aria-label={t('Departments')} aria-busy={page.isPlaceholderData}>
            {items.map((department) => (
              <li key={department.id} className="min-w-0">
                <DepartmentCard department={department} tenantId={tenantId} onDeleted={() => setFocus('name')} />
              </li>
            ))}
          </ul>
        ) : null}
        <DepartmentPager label={t('Department pages')} pages={directory} />
      </CardContent>
    </Card>
  )
}
