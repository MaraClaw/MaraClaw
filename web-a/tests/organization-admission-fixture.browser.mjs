// Synthetic organization admission HTTP records, never forwarded to an engine.
import assert from 'node:assert/strict'
import { bounded, responseBarrier, uuid } from './admission-fixture.browser.mjs'
import { organizationAdmission } from './organization-admission-fixtures.ts'

export { bounded, responseBarrier, uuid }
export const listPath = '/api/admin/organization-admissions'
const PAGE_SIZE = 50
// Rows differ by one minute, the lower the number the newer, so the queue reads founder-1, founder-2, founder-3...
const createdAt = (number) => new Date(Date.UTC(2026, 10, 1, 8) - number * 60_000).toISOString().replace('.000Z', 'Z')
const newestFirst = (left, right) => right.created_at.localeCompare(left.created_at) || right.id.localeCompare(left.id)
const reviewer = {
  id: uuid(8002), identity_id: uuid(8002), email: 'synthetic-reviewer@example.test',
  display_name: 'Synthetic Platform Reviewer', avatar_url: null, role: 'platform_admin',
  is_platform_admin: true, is_genesis: true, tenant_id: null, is_active: true,
  email_verified: true, must_change_password: false, created_at: '2026-10-20T00:00:00Z',
}
/** `queue: 'long'` adds fifty more pending requests (founder-10 to founder-59) so the pending queue spans two pages. */
export function makeFixture(receipt, name, queue = 'short') {
  const row = (number, organizationName) => ({
    ...organizationAdmission,
    id: uuid(number), organization_name: organizationName, email: `founder-${number}@example.test`,
    phone: '+84912345678', tier: 'max', plan: { id: 'max', name: 'Max', currency: 'USD', monthly_price_usd: 249, annual_price_usd: 2490,
      included_accounts: 15, additional_account_monthly_usd: 4, max_agents_per_account: 3,
      included_agents: 5, additional_agent_monthly_usd: 49, storage_limit_bytes: 5368709120, max_file_size_bytes: 52428800,
      daily_messages_per_agent: 200, guest_memory_bytes: 3221225472, guest_millicpus: 2000,
      guest_cpu_shares: 1536, guest_pids_limit: 768, workspace_disk_bytes: 5368709120, ocr_max_pages: 3, storage_addon_bytes: 10737418240,
      storage_addon_monthly_usd: 5, workspace_disk_addon_bytes: 5368709120, workspace_disk_addon_monthly_usd: 3 },
    status: 'pending', created_at: createdAt(number), reviewed_at: null, reviewed_by: null, review_note: null,
    credential_email_status: null, credential_email_error: null,
  })
  const delivered = (number, status) => ({ ...row(number, `Synthetic Delivery ${status}`), status: 'approved',
    reviewed_at: '2026-11-02T08:00:00Z', reviewed_by: reviewer.id, review_note: 'Approved synthetic request',
    credential_email_status: status, credential_email_error: status === 'failed' ? 'smtp_unavailable' : null })
  const fillers = queue === 'long' ? Array.from({ length: 50 }, (_, index) => row(index + 10, `Synthetic Filler ${index + 10}`)) : []
  const state = { receipt, name, rows: [row(1, 'Synthetic International Operations'), row(2, null), delivered(3, 'pending'), delivered(4, 'sent'), delivered(5, 'failed'), ...fillers],
    barriers: [], inFlight: new Set(), calls: [], listStatus: 200, decisionStatus: 200, retryStatus: 200,
    // Positions the server issued, by token: a request that names an unknown one, or another status's, is refused.
    positions: new Map(), issued: [] }
  /** Another reviewer's tab approves these requests behind the console's back. */
  state.decideElsewhere = (...numbers) => {
    for (const number of numbers) Object.assign(state.rows.find((item) => item.id === uuid(number)), { status: 'approved',
      reviewed_at: '2026-11-02T08:00:00Z', reviewed_by: reviewer.id, review_note: '', credential_email_status: 'pending' })
  }
  /** A new request arrives. */
  state.arrive = (number, organizationName) => { state.rows.push(row(number, organizationName)) }
  state.middleware = (incoming, outgoing) => {
    const work = respond(state, incoming, outgoing)
    state.inFlight.add(work); void work.finally(() => state.inFlight.delete(work))
  }
  return state
}
/** One page of a status, newest first, strictly below the position the console names; each continuation gets a new token. */
function page(state, params) {
  const position = params.cursor === undefined ? undefined : state.positions.get(params.cursor)
  assert.ok(params.cursor === undefined || position?.status === params.status, 'Unknown or foreign synthetic position')
  const rows = state.rows.filter((item) => item.status === params.status).sort(newestFirst)
  const below = position === undefined ? rows : rows.filter((item) => newestFirst(position, item) < 0)
  const items = below.slice(0, PAGE_SIZE), hasMore = below.length > PAGE_SIZE
  let nextCursor = null
  if (hasMore) {
    nextCursor = `gAAAAA+/=-position-${state.positions.size + 1}`
    state.positions.set(nextCursor, { status: params.status, created_at: items.at(-1).created_at, id: items.at(-1).id })
    state.issued.push(nextCursor)
  }
  return { items, has_more: hasMore, next_cursor: nextCursor }
}
async function respond(state, incoming, outgoing) {
  let barrier
  const url = new URL(incoming.url, 'http://synthetic.invalid')
  try {
    const chunks = []
    for await (const chunk of incoming) chunks.push(chunk)
    const raw = Buffer.concat(chunks).toString('utf8')
    const call = { scenario: state.name, path: url.pathname.replace(/\/$/u, ''), method: incoming.method,
      params: Object.fromEntries(url.searchParams), payload: raw ? JSON.parse(raw) : undefined }
    let body, status = 200, contentType = 'application/json'
    if (call.path === '/api/auth/me') body = reviewer
    else if (call.path === '/api/notifications/unread-count') body = { unread_count: 0 }
    else if (call.path === listPath) {
      assert.equal(call.method, 'GET'); assert.equal(call.params.limit, '50')
      assert.ok(['pending', 'approved', 'rejected'].includes(call.params.status))
      assert.equal(call.params.offset, undefined, 'The console pages by the server position and never by an offset')
      status = state.listStatus
      body = status === 200 ? page(state, call.params) : { detail: 'Synthetic organization queue unavailable' }
    } else if (call.path.endsWith('/evidence')) {
      assert.equal(call.method, 'GET'); assert.ok(state.rows.some((item) => call.path === `${listPath}/${item.id}/evidence`))
      contentType = 'image/png'
      body = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=', 'base64')
    } else {
      const match = /^\/api\/admin\/organization-admissions\/([\da-f-]+)\/(decision|retry-email)$/u.exec(call.path)
      assert.ok(match, `Unknown synthetic endpoint ${call.path}`); assert.equal(call.method, 'POST')
      const item = state.rows.find((candidate) => candidate.id === match[1]); assert.ok(item)
      if (match[2] === 'retry-email') {
        assert.equal(call.payload, undefined); assert.equal(item.status, 'approved'); assert.equal(item.credential_email_status, 'failed')
        status = state.retryStatus
        if (status === 200) { Object.assign(item, { credential_email_status: 'pending', credential_email_error: null }); body = item }
        else body = { detail: status === 409 ? 'The administrator has changed the password. Original credentials cannot be resent.' : 'Synthetic email retry unavailable.' }
      } else {
        assert.ok(['approve', 'reject'].includes(call.payload.decision))
        assert.ok(Object.keys(call.payload).every((key) => ['decision', 'note'].includes(key)))
        const decidedElsewhere = item.status !== 'pending'
        status = decidedElsewhere ? 409 : state.decisionStatus
        if (status === 200) {
          assert.ok(call.payload.decision !== 'approve' || item.organization_name !== null, 'Legacy approval must never be sent')
          Object.assign(item, { status: call.payload.decision === 'approve' ? 'approved' : 'rejected',
            credential_email_status: call.payload.decision === 'approve' ? 'pending' : null,
            reviewed_at: '2026-11-02T08:00:00Z', reviewed_by: reviewer.id, review_note: call.payload.note ?? '' })
          body = item
        } else if (decidedElsewhere) body = { detail: 'Organization admission request already has a different decision' }
        else body = { detail: status === 409 ? 'An organization with this name already exists.' : 'Synthetic provisioning unavailable.' }
      }
    }
    Object.assign(call, { status, response: structuredClone(body) }); state.calls.push(call); state.receipt.requests.push(call)
    barrier = state.barriers.find((candidate) => !candidate.released && candidate.match(call))
    if (barrier) { barrier.enter(call); await barrier.wait }
    if (!outgoing.destroyed) { outgoing.writeHead(status, { 'Content-Type': contentType, 'Cache-Control': 'no-store' }); outgoing.end(contentType === 'application/json' ? JSON.stringify(body) : body) }
  } catch (error) {
    state.receipt.violations.push({ path: url.pathname, message: String(error) })
    if (!outgoing.destroyed) { outgoing.writeHead(502); outgoing.end('{"detail":"Synthetic firewall blocked request"}') }
  } finally { barrier?.complete() }
}
