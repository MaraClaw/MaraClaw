import { zodResolver } from '@hookform/resolvers/zod'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Search } from 'lucide-react'
import { useEffect, useId, useState, type KeyboardEvent } from 'react'
import { useForm } from 'react-hook-form'
import { useSearchParams } from 'react-router-dom'
import { toast } from 'sonner'
import { z } from 'zod'

import { SectionRail, type SectionRailItem } from '@/components/layout/section-rail'
import { Badge } from '@/components/ui/badge'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { PasswordField } from '@/components/ui/password-field'
import { useSessionCurrent } from '@/hooks/use-auth'
import { useSessionMutation as useMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { createTavilyKey, deleteTavilyKey, listTavilyKeys, tavilyKeyConflict, type TavilyKey } from '@/lib/tavily-keys-api'
import { ApiError, formatApiDetail } from '@/lib/http'
import { tavilyKeyPresentation } from '@/lib/tavily-key-presentation'
import { SearchEngineAnalytics } from '@/pages/search-engine-analytics'

const sections = [
  { id: 'keys', label: 'Keys', icon: 'keys' },
  { id: 'analytics', label: 'Analytics', icon: 'analytics' },
] as const satisfies readonly SectionRailItem[]

type SearchEngineTab = (typeof sections)[number]['id']

const schema = z.object({
  label: z.string().trim().min(1, 'Enter a label').max(200, 'Label is too long'),
  api_key: z.string().trim().min(1, 'Enter a Tavily API key').max(512, 'Key is too long'),
})

type FormValues = z.infer<typeof schema>

function shortFingerprint(value: string): string {
  if (value.length <= 16) return value
  return `${value.slice(0, 8)}…${value.slice(-6)}`
}

export function SearchEnginePage() {
  const { t, owned } = useTranslation()
  const queryClient = useQueryClient()
  const isCurrent = useSessionCurrent()
  const formId = useId()
  const [searchParams, setSearchParams] = useSearchParams()
  const [formError, setFormError] = useState<string | null>(null)
  const [pendingRemoveId, setPendingRemoveId] = useState<string | null>(null)
  const tab: SearchEngineTab = searchParams.get('tab') === 'analytics' ? 'analytics' : 'keys'

  function setTab(next: SearchEngineTab) {
    // The address changes before the page renders it, so a second press in between must start from the address: the
    // rendered parameters would bring back what the first press dropped.
    const copy = new URLSearchParams(window.location.search)
    if (next === 'analytics') copy.set('tab', 'analytics')
    else {
      copy.delete('tab')
      copy.delete('company')
      copy.delete('range')
    }
    setSearchParams(copy, { replace: true })
  }

  const keys = useQuery({
    queryKey: ['admin-tavily-keys'],
    queryFn: ({ signal }) => listTavilyKeys(signal),
  })

  const {
    register,
    handleSubmit,
    reset,
    setError,
    formState: { errors, isSubmitting },
  } = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: { label: '', api_key: '' },
  })

  const remove = useMutation({
    mutationFn: deleteTavilyKey,
    onSuccess: (removed) => {
      setPendingRemoveId(null)
      void queryClient.invalidateQueries({ queryKey: ['admin-tavily-keys'] })
      toast.success(t('Removed {name}', { name: removed.label || t('Tavily key') }))
    },
    onError: (error) => {
      toast.error(error instanceof ApiError ? error.message : t('Could not remove key'))
    },
  })

  async function onSubmit(values: FormValues) {
    setFormError(null)
    try {
      const created = await createTavilyKey({
        label: values.label.trim(),
        api_key: values.api_key.trim(),
      })
      if (!isCurrent()) return
      reset()
      void queryClient.invalidateQueries({ queryKey: ['admin-tavily-keys'] })
      toast.success(t('Added {name}', { name: created.label || t('Tavily key') }))
    } catch (error) {
      if (!isCurrent()) return
      if (error instanceof ApiError) {
        const conflict = tavilyKeyConflict(error)
        if (conflict === 'label_taken') {
          setError('label', { type: 'server', message: 'Another key already uses this label' }, { shouldFocus: true })
          return
        }
        if (conflict === 'already_stored') {
          setFormError('This Tavily API key is already stored.')
          return
        }
        if (error.status === 403) {
          setFormError('Only a platform admin can manage search engine keys.')
          return
        }
        setFormError(formatApiDetail(error.detail) ?? 'Could not add key.')
        return
      }
      setFormError('Could not add key. Check your connection and try again.')
    }
  }

  function selectTab(next: SearchEngineTab) {
    setTab(next)
    queueMicrotask(() => document.getElementById(`search-engine-tab-${next}`)?.focus())
  }

  function onRailKeyDown(event: KeyboardEvent<HTMLElement>) {
    const order: SearchEngineTab[] = ['keys', 'analytics']
    const index = order.indexOf(tab)
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
      event.preventDefault()
      selectTab(order[(index + 1) % order.length] ?? 'keys')
    }
    if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
      event.preventDefault()
      selectTab(order[(index - 1 + order.length) % order.length] ?? 'keys')
    }
    if (event.key === 'Home') {
      event.preventDefault()
      selectTab('keys')
    }
    if (event.key === 'End') {
      event.preventDefault()
      selectTab('analytics')
    }
  }

  return (
    <div className="grid h-full min-h-0 grid-rows-[auto_auto_1fr] overflow-hidden md:grid-cols-[6rem_1fr] md:grid-rows-[auto_1fr]">
      <div className="min-w-0 bg-background px-6 py-4 md:col-start-2 md:row-start-1">
        <h1 className="font-display text-2xl font-semibold tracking-tight">{t('Search engine')}</h1>
        <p className="mt-2 text-muted-foreground">
          {tab === 'analytics'
            ? t('System-wide and per-company search activity from Tavily calls.')
            : t('Tavily keys used by digital employees. When a key hits quota, the engine tries the next one and wraps back to the first.')}
        </p>
      </div>
      <SectionRail
        items={sections.map((item) => ({ ...item, label: t(item.label) }))}
        active={tab}
        onSelect={selectTab}
        label={t('Search engine sections')}
        role="tablist"
        onKeyDown={onRailKeyDown}
        className="md:col-start-1 md:row-start-1 md:row-span-2"
        itemProps={(item, isActive) => ({
          role: 'tab',
          id: `search-engine-tab-${item.id}`,
          'aria-selected': isActive,
          'aria-controls': `search-engine-panel-${item.id}`,
          tabIndex: isActive ? 0 : -1,
        })}
      />
      <div className="min-h-0 overflow-y-auto overscroll-y-contain p-6 md:col-start-2 md:row-start-2">
          <div className="mx-auto flex w-full max-w-6xl flex-col gap-6">
      {tab === 'analytics' ? (
        <div
          id="search-engine-panel-analytics"
          role="tabpanel"
          aria-labelledby="search-engine-tab-analytics"
        >
          <SearchEngineAnalytics />
        </div>
      ) : null}

      {tab === 'keys' ? (
      <div
        id="search-engine-panel-keys"
        role="tabpanel"
        aria-labelledby="search-engine-tab-keys"
        className="flex flex-col gap-6"
      >
      <Card>
        <CardHeader>
          <CardTitle>{t('Add Tavily key')}</CardTitle>
          <CardDescription>
            {t('The secret is stored encrypted. The list shows a fingerprint only - you cannot read the key back after saving.')}
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form className="grid gap-4 sm:grid-cols-2" onSubmit={handleSubmit(onSubmit)} noValidate>
            <div className="space-y-2">
              <Label htmlFor={`${formId}-label`}>{t('Label')}</Label>
              <Input
                id={`${formId}-label`}
                autoComplete="off"
                placeholder={t('Production account')}
                aria-invalid={errors.label ? true : undefined}
                aria-describedby={errors.label ? `${formId}-label-error` : undefined}
                {...register('label')}
              />
              {errors.label ? (
                <p id={`${formId}-label-error`} className="text-xs text-destructive" role="alert">
                  {owned(errors.label.message)}
                </p>
              ) : null}
            </div>
            <div className="sm:col-span-2">
              <PasswordField
                id={`${formId}-key`}
                label={t('API key')}
                placeholder="tvly-..."
                autoComplete="off"
                hideLeadingIcon
                error={owned(errors.api_key?.message)}
                {...register('api_key')}
              />
            </div>
            {formError ? (
              <ErrorToast message={owned(formError)} />
            ) : null}
            <div className="sm:col-span-2">
              <Button type="submit" disabled={isSubmitting}>
                {isSubmitting ? <Loader2 className="size-4 animate-spin" aria-hidden /> : null}
                {t('Add key')}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {keys.isLoading ? <p className="text-sm text-muted-foreground">{t('Loading keys…')}</p> : null}
      {keys.error ? (
        <ErrorToast error={keys.error} message={keys.error instanceof ApiError ? keys.error.message : t('Failed to load keys')} />
      ) : null}

      {!keys.isLoading && (keys.data ?? []).length === 0 ? (
        <p className="text-sm text-muted-foreground">{t('No Tavily keys yet. Add one to enable search.')}</p>
      ) : null}

      <div className="grid gap-4">
        {(keys.data ?? []).map((key) => (
          <KeyCard
            key={key.id}
            item={key}
            lastKey={(keys.data ?? []).length === 1}
            pendingRemove={pendingRemoveId === key.id}
            removing={remove.isPending && remove.variables === key.id}
            onAskRemove={() => setPendingRemoveId(key.id)}
            onCancelRemove={() => setPendingRemoveId(null)}
            onConfirmRemove={() => remove.mutate(key.id)}
          />
        ))}
      </div>
      </div>
      ) : null}
          </div>
        </div>
    </div>
  )
}

function KeyCard({
  item,
  lastKey,
  pendingRemove,
  removing,
  onAskRemove,
  onCancelRemove,
  onConfirmRemove,
}: {
  item: TavilyKey
  lastKey: boolean
  pendingRemove: boolean
  removing: boolean
  onAskRemove: () => void
  onCancelRemove: () => void
  onConfirmRemove: () => void
}) {
  const { t, owned, date, number } = useTranslation()
  const formatWhen = (value: string | null) => value ? date(value) : t('Never')
  const [, refreshClock] = useState(0)
  const presentation = tavilyKeyPresentation(item, Date.now())
  useEffect(() => {
    if (presentation.cooldownUntil === null) return
    const deadline = Date.parse(presentation.cooldownUntil)
    let timeout: number
    function schedule() {
      const remaining = deadline - Date.now()
      if (remaining <= 0) {
        refreshClock((value) => value + 1)
        return
      }
      timeout = window.setTimeout(schedule, Math.min(remaining, 2_147_483_647))
    }
    schedule()
    return () => window.clearTimeout(timeout)
  }, [presentation.cooldownUntil])
  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-4">
        <div>
          <CardTitle className="flex items-center gap-2">
            <Search className="size-4" aria-hidden />
            {item.label || t('Untitled key')}
          </CardTitle>
          <CardDescription title={item.fingerprint}>
            {t('Position {position}', { position: number(item.position + 1) })} · {shortFingerprint(item.fingerprint)}
          </CardDescription>
        </div>
        <Badge variant={presentation.variant}>{owned(presentation.label)}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-muted-foreground">
          <span>{t('Last used {date}', { date: formatWhen(item.last_used_at) })}</span>
          <span>{t('Added {date}', { date: formatWhen(item.created_at) })}</span>
          {presentation.cooldownUntil ? (
            <span>{t('Cooldown until {date}', { date: formatWhen(presentation.cooldownUntil) })}</span>
          ) : null}
        </div>
        {pendingRemove ? (
          <div className="flex flex-col gap-2">
            <p className="text-sm text-muted-foreground" role="status">
              {lastKey
                ? t('This is the last key. Search will stop until you add another. In-flight requests on this key will fail.')
                : t('Agents will fail over to the next key. In-flight requests on this key will fail.')}
            </p>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" variant="destructive" size="sm" disabled={removing} onClick={onConfirmRemove}>
                {removing ? <Loader2 className="size-4 animate-spin" aria-hidden /> : null}
                {t('Confirm remove')}
              </Button>
              <Button type="button" variant="ghost" size="sm" disabled={removing} onClick={onCancelRemove}>
                {t('Cancel')}
              </Button>
            </div>
          </div>
        ) : (
          <div>
            <Button type="button" variant="ghost" size="sm" onClick={onAskRemove} aria-label={t('Remove {name}', { name: item.label || t('Untitled key') })}>
              {t('Remove')}
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
