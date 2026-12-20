import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { safeNotificationLink } from '../src/lib/notification-links.ts'
import type { UserOut } from '../src/lib/types/auth.ts'
import {
  canBuyCapacity, canManageCapacityPaymentSettings, canReviewCapacityPayments, canViewCapacityOrders,
} from '../src/lib/types/auth-guards.ts'
import { adminUser } from './helpers.ts'
import { capacityOrderId } from './capacity-fixtures.ts'

const orgAdmin = adminUser()
const platformAdmin: UserOut = { ...adminUser('platform-a'), role: 'platform_admin', tenant_id: null, is_platform_admin: true }
const genesisPlatformAdmin: UserOut = { ...platformAdmin, is_genesis: true }
const genesisOrgAdmin: UserOut = { ...orgAdmin, is_genesis: true }

const cases: readonly (readonly [string, UserOut | null | undefined, { buy: boolean; view: boolean; review: boolean; settings: boolean }])[] = [
  ['an active organization admin', orgAdmin, { buy: true, view: true, review: false, settings: false }],
  ['the genesis organization admin', genesisOrgAdmin, { buy: true, view: true, review: false, settings: false }],
  ['an organization admin without a company', { ...orgAdmin, tenant_id: null }, { buy: false, view: false, review: false, settings: false }],
  ['a deactivated organization admin', { ...orgAdmin, is_active: false }, { buy: false, view: false, review: false, settings: false }],
  ['an additional platform admin', platformAdmin, { buy: false, view: true, review: true, settings: false }],
  ['the genesis platform admin', genesisPlatformAdmin, { buy: false, view: true, review: true, settings: true }],
  ['a deactivated platform admin', { ...genesisPlatformAdmin, is_active: false }, { buy: false, view: false, review: false, settings: false }],
  ['an organization admin flagged as a platform admin', { ...orgAdmin, is_platform_admin: true }, { buy: false, view: true, review: true, settings: false }],
  ['a member', { ...orgAdmin, role: 'member' }, { buy: false, view: false, review: false, settings: false }],
  ['a signed-out visitor', null, { buy: false, view: false, review: false, settings: false }],
  ['an unknown user', undefined, { buy: false, view: false, review: false, settings: false }],
]

for (const [label, user, expected] of cases) {
  test(`capacity access for ${label}`, () => {
    assert.deepEqual({
      buy: canBuyCapacity(user), view: canViewCapacityOrders(user), review: canReviewCapacityPayments(user), settings: canManageCapacityPaymentSettings(user),
    }, expected)
  })
}

test('one Payments nav entry covers both review queues and is gated like its route', () => {
  const shell = readFileSync(new URL('../src/components/layout/admin-shell.tsx', import.meta.url), 'utf8')
  const entries = [...(shell.match(/const navItems:[\s\S]*?=\s*\[([\s\S]*?)\n\]/)?.[1] ?? '').matchAll(/\{\s*to:\s*'([^']+)'([^{}]*)\}/g)]
  const payments = entries.filter((entry) => entry[1] === '/payments')
  const labels = entries.map((entry) => /label:\s*'([^']+)'/.exec(entry[2] ?? '')?.[1])
  assert.equal(payments.length, 1)
  assert.match(payments[0]?.[2] ?? '', /label:\s*'Payments'/)
  assert.match(payments[0]?.[2] ?? '', /paymentReviewOnly:\s*true/)
  assert.equal(entries.some((entry) => entry[1] === '/capacity-payments' || entry[1] === '/transfer-payments'), false)
  assert.equal(new Set(labels).size, labels.length)
  assert.equal(entries.some((entry) => entry[1] === '/capacity-orders'), false)
  assert.match(shell, /paymentReviewOnly && !paymentAccess\.canReview/)
  assert.doesNotMatch(shell, /capacityReviewOnly/)
})

test('the routes use the same predicates as the nav and the order page stays out of the nav', () => {
  const routes = readFileSync(new URL('../src/routes/index.tsx', import.meta.url), 'utf8')
  assert.match(routes, /function CapacityReviewRoute\(\)[\s\S]*?canReviewCapacityPayments\(user\) \? <Outlet \/> : <Navigate to="\/" replace \/>/)
  assert.match(routes, /function CapacityOrderRoute\(\)[\s\S]*?canViewCapacityOrders\(user\) \? <Outlet \/> : <Navigate to="\/" replace \/>/)
  assert.match(routes, /function BoardsRoute\(\)[\s\S]*?canManageBoards\(user\) \? <Outlet \/> : <Navigate to="\/" replace \/>/)
  assert.match(routes, /<Route element=\{<BoardsRoute \/>\}>\s*<Route path="boards" element=\{<BoardsPage \/>\} \/>\s*<Route path="boards\/:boardId" element=\{<BoardPage \/>\} \/>\s*<\/Route>/)
  assert.match(routes, /<Route element=\{<TransferReviewRoute \/>\}>\s*<Route path="payments" element=\{<PaymentsPage \/>\} \/>\s*<Route path="transfer-payments" element=\{<Navigate to="\/payments" replace \/>\} \/>\s*<Route path="transfer-payments\/:id" element=\{<TransferPaymentDetailPage \/>\} \/>/)
  assert.match(routes, /<Route element=\{<CapacityReviewRoute \/>\}>\s*<Route path="capacity-payments" element=\{<Navigate to="\/payments\?tab=capacity" replace \/>\} \/>\s*<Route path="capacity-payments\/:orderId" element=\{<CapacityPaymentDetailPage \/>\} \/>/)
  assert.match(routes, /<Route element=\{<CapacityOrderRoute \/>\}>\s*<Route path="capacity-orders\/:orderId" element=\{<CapacityOrderPage \/>\} \/>/)
})

test('capacity notifications open only an exact order or payment id', () => {
  const links = [
    `/capacity-payments/${capacityOrderId}`, `/capacity-orders/${capacityOrderId}`, `/capacity-orders/${capacityOrderId.toUpperCase()}`,
    '/capacity-payments', '/capacity-orders', '/capacity-orders/', '/capacity-orders/not-a-uuid', `/capacity-orders/${capacityOrderId}?next=/users`,
    `/capacity-orders/${capacityOrderId}/evidence`, `/capacity-orders/../users`, `//external.test/capacity-orders/${capacityOrderId}`,
    `/capacity-other/${capacityOrderId}`, `/capacity-orders/${capacityOrderId}\n`, null,
  ]
  assert.deepEqual(links.map(safeNotificationLink), [
    links[0], links[1], links[2], null, null, null, null, null, null, null, null, null, null, null,
  ])
})

test('board notifications open only an exact board id, with an optional ticket id, on the Boards route', () => {
  const board = '6a000000-0000-4000-8000-000000000001'
  const ticket = '6b000000-0000-4000-8000-000000000002'
  const links = [
    `/app/boards/${board}`, `/app/boards/${board}?ticket=${ticket}`, `/app/boards/${board.toUpperCase()}`,
    '/app/boards', '/app/boards/', '/app/boards/not-a-uuid', `/app/boards/${board}?ticket=not-a-uuid`, `/app/boards/${board}?next=/users`,
    `/app/boards/${board}?ticket=${ticket}&next=/users`, `/app/boards/${board}/columns`, `/app/boardsx/${board}`, `/app/boards/../users`,
    `//external.test/app/boards/${board}`, `/app/boards/${board}\n`, `/boards/${board}`,
  ]
  assert.deepEqual(links.map(safeNotificationLink), [
    `/boards/${board}`, `/boards/${board}?ticket=${ticket}`, `/boards/${board.toUpperCase()}`,
    null, null, null, null, null, null, null, null, null, null, null, null,
  ])
})

test('existing notification destinations are unchanged', () => {
  assert.equal(safeNotificationLink('/users'), '/users')
  assert.equal(safeNotificationLink('/organization-admissions'), '/organization-admissions')
  assert.equal(safeNotificationLink('/agent-deletion-requests'), '/agent-deletion-requests')
  assert.equal(safeNotificationLink('/capacity-payments-evil'), null)
})
