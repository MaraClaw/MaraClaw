import { LogOut } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef } from 'react'
import { Link, Outlet, useLocation } from 'react-router-dom'

import { MaraClawLogo } from '@/components/brand/maraclaw-logo'
import { NavIcon, type NavIconName } from '@/components/layout/nav-icon'
import { ThemeToggle } from '@/components/theme-toggle'
import { useTranslation } from '@/hooks/use-translation'
import type { PlainMessageKey } from '@/lib/translations'
import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { useAuth } from '@/hooks/use-auth'
import { useNotificationUnreadCount } from '@/hooks/use-notifications'
import { useTransferReviewAccess } from '@/hooks/use-transfer-reviews'
import { canManageBoards, canManageInvitations, canPayOrganizationRenewals, canReviewAdmissions, canReviewAgentDeletions, canSendBroadcast, canViewClawbook, isPlatformAdminUser } from '@/lib/types/auth-guards'
import { cn } from '@/lib/utils'

type NavItem = {
  to: string
  /** Detail paths owned by this entry that sit outside its own prefix. */
  aliases?: readonly string[]
  label: PlainMessageKey
  icon: NavIconName
  end?: boolean
  platformAdminOnly?: boolean
  broadcastOnly?: boolean
  invitationsOnly?: boolean
  admissionReviewOnly?: boolean
  agentDeletionReviewOnly?: boolean
  paymentReviewOnly?: boolean
  clawbookOnly?: boolean
  boardsOnly?: boolean
  renewalPayerOnly?: boolean
}

const navItems: NavItem[] = [
  { to: '/', label: 'Overview', icon: 'overview', end: true },
  { to: '/notifications', label: 'Notifications', icon: 'notifications' },
  { to: '/companies', label: 'Companies', icon: 'companies', platformAdminOnly: true },
  { to: '/search-engine', label: 'Search', icon: 'search', platformAdminOnly: true },
  { to: '/openclaw-updates', label: 'Updates', icon: 'updates', platformAdminOnly: true },
  { to: '/upgrade-signals', label: 'Upgrade signals', icon: 'upgrade-signals', platformAdminOnly: true },
  { to: '/users', label: 'Users', icon: 'users' },
  { to: '/clawbook', label: 'Clawbook', icon: 'clawbook', clawbookOnly: true },
  { to: '/boards', label: 'Boards', icon: 'kanban', boardsOnly: true },
  { to: '/invitations', label: 'Invitations', icon: 'invitations', invitationsOnly: true },
  { to: '/activity', label: 'Activity', icon: 'activity' },
  { to: '/admission-approvals', label: 'Admissions', icon: 'admissions', admissionReviewOnly: true },
  { to: '/agent-deletion-requests', label: 'Agent deletions', icon: 'agent-deletions', agentDeletionReviewOnly: true },
  { to: '/payments', label: 'Payments', icon: 'analytics', aliases: ['/transfer-payments', '/capacity-payments', '/organization-billing/review'], paymentReviewOnly: true },
  { to: '/organization-billing/invoices', label: 'Organization billing', icon: 'analytics', renewalPayerOnly: true },
  { to: '/broadcast', label: 'Broadcast', icon: 'overview', broadcastOnly: true },
  { to: '/models', label: 'Models', icon: 'models' },
  { to: '/tools', label: 'Tools', icon: 'tools' },
  { to: '/settings', label: 'Settings', icon: 'settings' },
]

function matchesNavItem({ to, end, aliases = [] }: NavItem, pathname: string): boolean {
  if (end) return pathname === to
  return [to, ...aliases].some((path) => pathname === path || pathname.startsWith(`${path}/`))
}

function navItemClass(compact: boolean, extra?: string) {
  return cn(
    'relative flex touch-manipulation select-none flex-col items-center justify-center text-muted-foreground',
    compact
      ? 'min-h-14 shrink-0 gap-1 rounded-lg px-3 py-2'
      : 'min-h-18 w-full gap-1.5 rounded-xl px-2 py-2.5',
    extra,
  )
}

function NavItemContent({
  icon,
  label,
  compact,
  active = false,
  dimmed = false,
  unreadCount,
}: {
  icon: NavIconName
  label: string
  compact?: boolean
  active?: boolean
  dimmed?: boolean
  readonly unreadCount?: number
}) {
  return (
    <>
      <span className="relative inline-flex shrink-0">
        <NavIcon
          name={icon}
          active={active}
          className={cn(compact ? 'size-8' : 'size-12', dimmed && 'opacity-50')}
        />
        {unreadCount !== undefined && unreadCount > 0 ? (
          <Badge className="absolute -end-1 -top-1 min-w-5 px-1.5 py-0 text-center tabular-nums" aria-hidden>
            {unreadCount > 99 ? '99+' : unreadCount}
          </Badge>
        ) : null}
      </span>
      <span
        className={cn(
          'max-w-full text-center font-medium leading-tight text-pretty',
          compact ? 'text-xs' : 'text-sm',
        )}
      >
        {label}
      </span>
    </>
  )
}

function NavItems({
  onNavigate,
  compact,
  unreadCount,
}: {
  onNavigate?: () => void
  compact?: boolean
  readonly unreadCount?: number
}) {
  const { mustChangePassword, user } = useAuth()
  const { t, number } = useTranslation()
  const { pathname } = useLocation()
  const platformAdmin = isPlatformAdminUser(user)
  const paymentAccess = useTransferReviewAccess()

  return (
    <>
      {navItems.map((item) => {
        const { to, label, icon, platformAdminOnly, broadcastOnly, invitationsOnly, admissionReviewOnly, agentDeletionReviewOnly, paymentReviewOnly, clawbookOnly, boardsOnly, renewalPayerOnly } = item
        if (platformAdminOnly && !platformAdmin) return null
        if (broadcastOnly && !canSendBroadcast(user)) return null
        if (invitationsOnly && !canManageInvitations(user)) return null
        if (admissionReviewOnly && !canReviewAdmissions(user)) return null
        if (agentDeletionReviewOnly && !canReviewAgentDeletions(user)) return null
        if (paymentReviewOnly && !paymentAccess.canReview) return null
        if (renewalPayerOnly && !canPayOrganizationRenewals(user)) return null
        if (clawbookOnly && !canViewClawbook(user)) return null
        if (boardsOnly && !canManageBoards(user)) return null
        const notificationCount = to === '/notifications' ? unreadCount : undefined
        const locked = mustChangePassword && to !== '/settings'
        const matched = matchesNavItem(item, pathname)
        if (locked) {
          return (
            <span
              key={to}
              className={navItemClass(
                Boolean(compact),
                compact
                  ? 'text-muted-foreground/50'
                  : 'cursor-not-allowed text-muted-foreground/40',
              )}
              title={t('Change your password to open the rest of the console')}
              aria-disabled="true"
            >
              <NavItemContent icon={icon} label={t(label)} compact={compact} dimmed />
            </span>
          )
        }
        return (
          <Link
            key={to}
            to={to}
            onClick={onNavigate}
            aria-current={matched ? 'page' : undefined}
            aria-label={notificationCount === undefined ? undefined : t('{label}, {count} unread', { label: t(label), count: number(notificationCount) })}
            className={
              navItemClass(
                Boolean(compact),
                cn(
                  'transition-[color,transform] duration-150 ease-out hover:text-foreground',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
                  'active:scale-[0.96] motion-reduce:active:scale-100 motion-reduce:transition-none',
                  matched && 'text-foreground',
                ),
              )
            }
          >
            <NavItemContent
              icon={icon}
              label={t(label)}
              compact={compact}
              active={matched}
              unreadCount={notificationCount}
            />
          </Link>
        )
      })}
    </>
  )
}

export function AdminShell() {
  const { t } = useTranslation()
  const { user, logout, mustChangePassword } = useAuth()
  const unread = useNotificationUnreadCount()
  const { pathname } = useLocation()
  const mobileNav = useRef<HTMLElement>(null)
  useLayoutEffect(() => {
    const rail = mobileNav.current
    const activePath = navItems.find((item) => matchesNavItem(item, pathname))?.to
    const active = rail?.querySelector<HTMLAnchorElement>(`[aria-current="page"][href="${activePath}"]`)
    if (!rail || !active || rail.clientWidth === 0) return
    const bounds = rail.getBoundingClientRect()
    const target = active.getBoundingClientRect()
    rail.scrollLeft += Math.max(0, target.right - bounds.right) + Math.min(0, target.left - bounds.left)
  }, [pathname])
  const section = navItems.find((item) => matchesNavItem(item, pathname))
  useEffect(() => {
    if (!section) return
    document.title = `${t(section.label)} - MaraClaw Admin`
    return () => { document.title = 'MaraClaw Admin' }
  }, [section, t])
  const flushMain = pathname.startsWith('/search-engine') || pathname === '/payments' || pathname.startsWith('/boards/')

  return (
    <div className="flex h-svh overflow-hidden bg-background">
      <aside className="hidden h-full w-48 shrink-0 flex-col border-r border-border bg-card/70 md:flex">
        <Link to="/" className="flex items-center gap-2.5 px-4 py-5">
          <MaraClawLogo className="size-9" />
          <div className="min-w-0">
            <p className="font-display text-sm font-semibold">MaraClaw</p>
            <p className="truncate text-xs text-muted-foreground">{t('Admin Console')}</p>
          </div>
        </Link>
        <nav className="flex flex-1 flex-col gap-1 overflow-y-auto px-2" aria-label={t('Admin')}>
          <NavItems unreadCount={unread.data?.unread_count} />
          {mustChangePassword ? (
            <p className="px-2 pt-2 text-center text-xs leading-relaxed text-muted-foreground">
              {t('Change your password in Settings to unlock the rest of the console.')}
            </p>
          ) : null}
        </nav>
        <div className="border-t border-border p-3">
          <p className="flex items-center gap-2 px-2 text-xs font-medium">
            <Avatar name={user?.display_name || user?.email || ''} src={user?.avatar_url} kind="person" />
            <span className="min-w-0 truncate">{user?.display_name}</span>
          </p>
          <p className="mt-1.5 truncate px-2 text-xs text-muted-foreground">{user?.email}</p>
          <div className="mt-2 flex items-center gap-1">
            <ThemeToggle />
            <Button variant="ghost" size="sm" className="flex-1" onClick={logout}>
              <LogOut className="size-3.5" aria-hidden />
              {t('Sign out')}
            </Button>
          </div>
        </div>
      </aside>

      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="shrink-0 border-b border-border px-4 py-3 md:hidden">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Link to="/" className="flex items-center gap-2">
              <MaraClawLogo className="size-8" />
              <span className="font-display text-sm font-semibold">{t('Admin')}</span>
            </Link>
            <div className="flex items-center gap-1">
              <ThemeToggle />
              <Button variant="ghost" size="sm" onClick={logout}>
                <LogOut className="size-3.5" aria-hidden />
                {t('Sign out')}
              </Button>
            </div>
          </div>
          <nav
            ref={mobileNav}
            className="mt-3 flex gap-1 overflow-x-auto pe-6 [scroll-padding-inline:1.5rem]"
            aria-label={t('Admin')}
          >
            <NavItems compact unreadCount={unread.data?.unread_count} />
          </nav>
        </header>
        <main
          id="main"
          className={cn(
            'min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-y-contain',
            !flushMain && 'p-6',
          )}
        >
          <Outlet />
        </main>
      </div>
    </div>
  )
}
