import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Search } from 'lucide-react'
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useSearchParams } from 'react-router-dom'
import { toast } from 'sonner'

import { CompanyPicker, useCompanyPicker } from '@/components/companies/company-picker'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { UserCard } from '@/components/users/user-card'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { useSessionMutation as useMutation } from '@/hooks/use-session-mutation'
import { ApiError } from '@/lib/http'
import { isGenesisAdmin, isPlatformAdminUser } from '@/lib/types/auth-guards'
import {
  asAdminUser,
  isEndUserRole,
  listPlatformAdmins,
  setOrgAdminActive,
  setPlatformAdminActive,
  setUserActive,
  type AdminUser,
} from '@/lib/users-api'
import { UsersCapacity } from '@/pages/users-capacity'
import { TenantUsers } from '@/pages/users-departments'
import { readUsersAnchor, resetUsersPagination, useUsersPagination, usersAnchorKey, usersAnchorStep, type UsersAnchor } from '@/pages/users-pagination'
import { anchorDelta } from '@/pages/users-roster-window'
import { useUsersRosterExport } from '@/pages/users-roster-export'

export function UsersPage() {
  const { t, owned } = useTranslation()
  const { user, owner } = useAuth()
  const queryClient = useQueryClient()
  const platformAdmin = isPlatformAdminUser(user)
  const genesis = isGenesisAdmin(user)
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const root = useRef<HTMLDivElement>(null)
  // The row this history entry was left from (user detail), read once; it never applies to another entry.
  const [anchor, setAnchor] = useState(() => readUsersAnchor(sessionStorage.getItem(usersAnchorKey), location.key))
  const search = params.get('q') ?? ''
  const companyId = params.get('company') ?? ''
  const filterId = useId()

  const companies = useCompanyPicker({
    value: companyId,
    enabled: platformAdmin,
    preselect: { ownCompanyId: user?.tenant_id },
  })

  const tenantId = platformAdmin ? companies.company?.id ?? null : user?.tenant_id ?? null

  const rosterExport = useUsersRosterExport({ tenantId, search }, owner)

  const updateListState = useCallback((patch: { q?: string; company?: string }, replace = true) => {
    rosterExport.retire()
    setParams(
      (current) => {
        const next = new URLSearchParams(current)
        if (patch.q !== undefined) {
          if (patch.q) next.set('q', patch.q)
          else next.delete('q')
        }
        if (patch.company !== undefined) {
          if (patch.company) next.set('company', patch.company)
          else next.delete('company')
        }
        return next
      },
      { replace },
    )
  }, [setParams, rosterExport.retire])

  useEffect(() => {
    if (companies.defaultCompanyId) updateListState({ company: companies.defaultCompanyId })
  }, [companies.defaultCompanyId, updateListState])

  useEffect(() => { sessionStorage.removeItem(usersAnchorKey) }, [])

  const users = useUsersPagination({ tenantId, search, generation: owner.generation })

  const platformAdmins = useQuery({
    queryKey: ['admin-platform-admins'],
    queryFn: ({ signal }) => listPlatformAdmins(signal),
    enabled: platformAdmin,
  })

  const platformRows = useMemo(
    () => (platformAdmins.data ?? []).map((admin) => asAdminUser(admin)),
    [platformAdmins.data],
  )

  const visibleCompany = users.data?.pages.flatMap((page) => page.items) ?? []

  // Restore: page forward (at most the recorded page count) until the anchor row loads, then place it; else go to the top.
  // A failed page waits for Retry users; picking another company or search (a new history entry) retires the restore.
  const anchorStep = anchor ? usersAnchorStep(anchor, {
    visit: location.key, tenantId, search, pages: users.data?.pages, hasNextPage: users.hasNextPage,
    isFetching: users.isFetching, isFetchNextPageError: users.isFetchNextPageError,
  }, platformAdmin && platformAdmins.isPending ? null : platformRows.map((row) => row.id)) : null
  const platformAnchor = anchorStep === 'place' && anchor && platformRows.some((row) => row.id === anchor.userId) ? anchor : null
  const loadedPages = users.data?.pages.length ?? 0
  const { fetchNextPage } = users

  useEffect(() => {
    if (anchorStep === 'next') void fetchNextPage({ cancelRefetch: false })
    if (anchorStep === 'retire') setAnchor(null)
    if (anchorStep !== 'top') return
    const scroller = root.current?.closest('main')
    if (scroller) scroller.scrollTop = 0
    setAnchor(null)
  }, [anchorStep, loadedPages, fetchNextPage])

  useLayoutEffect(() => {
    if (!platformAnchor) return
    const card = root.current?.querySelector(`[data-user-anchor="${CSS.escape(platformAnchor.userId)}"]`)
    const scroller = root.current?.closest('main')
    if (!card || !scroller) return
    scroller.scrollTop += anchorDelta(card, platformAnchor.offset, scroller)
    setAnchor(null)
  })

  function rememberAnchor(userId: string, offset: number) {
    const record: UsersAnchor = { tenantId, search, visit: location.key, userId, offset, pages: Math.max(1, loadedPages) }
    sessionStorage.setItem(usersAnchorKey, JSON.stringify(record))
  }
  const visiblePlatform = useMemo(() => filterUsers(platformRows, search), [platformRows, search])

  function canToggle(row: AdminUser): boolean {
    if (!user || row.id === user.id || row.is_genesis) return false
    if (isEndUserRole(row.role)) {
      return platformAdmin || Boolean(user.tenant_id && row.tenant_id === user.tenant_id)
    }
    if (row.role === 'platform_admin') {
      return genesis && platformAdmin
    }
    if (row.role === 'org_admin') {
      return genesis && user.role === 'org_admin' && Boolean(user.tenant_id && row.tenant_id === user.tenant_id)
    }
    return false
  }

  const toggle = useMutation({
    mutationFn: async ({ row, isActive }: { row: AdminUser; isActive: boolean }) => {
      if (row.role === 'platform_admin') {
        const updated = await setPlatformAdminActive(row.id, isActive)
        return asAdminUser(updated)
      }
      if (row.role === 'org_admin') {
        return setOrgAdminActive(row.id, isActive)
      }
      return setUserActive(row.id, isActive)
    },
    onSuccess: (updated, { row }) => {
      if (row.tenant_id) void resetUsersPagination(queryClient, row.tenant_id)
      if (row.role === 'platform_admin') void queryClient.invalidateQueries({ queryKey: ['admin-platform-admins'] })
      void queryClient.invalidateQueries({ queryKey: ['admin-companies'] })
      toast.success(t(updated.is_active ? 'Activated {name}' : 'Deactivated {name}', { name: updated.display_name || updated.email || t('user') }))
    },
    onError: (error) => {
      toast.error(error instanceof ApiError ? error.message : t('Could not update user'))
    },
  })

  return (
    <div ref={root} className="mx-auto flex w-full max-w-5xl flex-col gap-6">
      <div>
        <h1 className="font-display text-2xl font-semibold tracking-tight">{t('Users')}</h1>
        <p className="mt-2 text-muted-foreground">
          {t('Activate or deactivate people and manage their departments. Platform admins are listed separately.')}
        </p>
      </div>

      {platformAdmin ? (
        <CompanyPicker
          picker={companies}
          label={t('Company')}
          labelClassName="font-normal text-muted-foreground"
          unknownLabel={t('Unknown company')}
          className="sm:max-w-md"
          onChange={(company) => updateListState({ company })}
        />
      ) : null}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
        <label htmlFor={`${filterId}-search`} className="grid min-w-0 flex-1 gap-1.5 text-sm">
          <span className="text-muted-foreground">{t('Search')}</span>
          <span className="relative">
            <Search
              className="pointer-events-none absolute top-1/2 left-3.5 size-4 -translate-y-1/2 text-muted-foreground"
              aria-hidden
            />
            <Input
              id={`${filterId}-search`}
              type="search"
              value={search}
              onChange={(event) => updateListState({ q: event.target.value })}
              placeholder={t('Name or email')}
              className="pl-10"
            />
          </span>
        </label>
        <Button type="button" variant="outline" disabled={!tenantId || rosterExport.pending} aria-busy={rosterExport.pending} onClick={rosterExport.start}>
          {t(rosterExport.pending ? 'Exporting company CSV…' : 'Export company CSV')}
        </Button>
      </div>

      {rosterExport.message ? <p role="status" className="text-sm text-muted-foreground">{owned(rosterExport.message)}</p> : null}
                {rosterExport.error ? <ErrorToast message={rosterExport.ownedError ? owned(rosterExport.error) : rosterExport.error} /> : null}

      {companies.error ? (
        <ErrorToast error={companies.error} message={companies.error instanceof ApiError ? companies.error.message : t('Failed to load companies')} />
      ) : null}

      {platformAdmin && companies.noCompanies ? (
        <p className="text-sm text-muted-foreground">{t('No companies yet.')}</p>
      ) : null}

      {platformAdmin ? (
        <div className="flex flex-col gap-4">
          <div>
            <h2 className="font-display text-lg font-semibold tracking-tight">{t('Platform admins')}</h2>
            <p className="mt-1 text-sm text-muted-foreground">
              {t('Not members of the selected company. Genesis can activate additional platform admins.')}
            </p>
          </div>
          {platformAdmins.isLoading ? (
            <p className="text-sm text-muted-foreground">{t('Loading platform admins…')}</p>
          ) : null}
          {platformAdmins.error ? (
            <ErrorToast error={platformAdmins.error} message={platformAdmins.error instanceof ApiError
                ? platformAdmins.error.message
                : t('Failed to load platform admins')} />
          ) : null}
          {!platformAdmins.isLoading && !platformAdmins.error && visiblePlatform.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {search.trim() ? t('No platform admins match “{search}”.', { search: search.trim() }) : t('No platform admins.')}
            </p>
          ) : null}
          <div className="grid gap-4">
            {visiblePlatform.map((row) => (
              <UserCard
                key={row.id}
                row={row}
                canToggle={canToggle(row)}
                pending={toggle.isPending}
                onToggle={() => toggle.mutate({ row, isActive: !row.is_active })}
                onOpen={(offset) => rememberAnchor(row.id, offset)}
              />
            ))}
          </div>
        </div>
      ) : null}

      {tenantId ? <UsersCapacity key={tenantId} tenantId={tenantId} /> : null}

      {/* The windowed roster compensates its own row size changes, so browser scroll anchoring must not add a second shift. */}
      <div className="flex flex-col gap-4 [overflow-anchor:none]">
        {platformAdmin ? (
          <div>
            <h2 className="font-display text-lg font-semibold tracking-tight">{t('Company users')}</h2>
            <p className="mt-1 text-sm text-muted-foreground">{t('People in the selected company.')}</p>
          </div>
        ) : null}
        {users.isFetching ? <p role="status" className="text-sm text-muted-foreground">{t('Loading users…')}</p> : null}
        {users.error ? (
          <ErrorToast error={users.error} message={users.error instanceof ApiError ? users.error.message : t('Failed to load users')} />
        ) : null}
        {users.error ? <Button variant="outline" className="self-start" disabled={users.isFetching} onClick={() => void (users.isFetchNextPageError ? users.fetchNextPage() : users.refetch())}>{t('Retry users')}</Button> : null}

        {!users.isLoading && !users.error && tenantId && visibleCompany.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {search.trim() ? t('No users match “{search}”.', { search: search.trim() }) : t('No users in this company.')}
          </p>
        ) : null}

        {tenantId ? (
          <TenantUsers
            key={tenantId}
            tenantId={tenantId}
            pages={users.data?.pages ?? []}
            canToggle={canToggle}
            pending={toggle.isPending}
            onToggle={(row) => toggle.mutate({ row, isActive: !row.is_active })}
            onOpen={(row, offset) => rememberAnchor(row.id, offset)}
            anchor={anchorStep === 'place' && !platformAnchor ? anchor : null}
            onAnchored={() => setAnchor(null)}
          />
        ) : null}
        {users.hasNextPage ? (
          <Button variant="outline" className="self-start" disabled={users.isFetching} onClick={() => void users.fetchNextPage({ cancelRefetch: false })}>{t('Load more users')}</Button>
        ) : null}
        {users.isSuccess && !users.hasNextPage && visibleCompany.length > 0 ? <p role="status" className="text-sm text-muted-foreground">{t('All matching users loaded.')}</p> : null}
      </div>
    </div>
  )
}

function filterUsers(rows: AdminUser[], search: string): AdminUser[] {
  const needle = search.trim().toLowerCase()
  if (!needle) return rows
  return rows.filter((row) => {
    const haystack = `${row.display_name ?? ''} ${row.email ?? ''}`.toLowerCase()
    return haystack.includes(needle)
  })
}
