// COMPANY_OPERATIONS_ARTIFACTS=/persistent/evidence node tests/company-operations.browser.mjs
import assert from 'node:assert/strict'
import { expect } from '@playwright/test'
import { company, companyHarness } from './company-operations-harness.mjs'
import { emptyManagedStorage, runtimePage, tierPreview, unsettledManagedStorage } from './company-operations-fixtures.ts'

const harness = await companyHarness()
const MIB = 1024 ** 2
const [template] = runtimePage.items
const unsettledExpected = ['1 GiB', '256 MiB of 1 GiB charged (25%) on 5 keys', '64 MiB on 2 keys']
// Each storage case: what the engine sends and the three values the card reads (or 'local' for a null breakdown).
const storageCases = [
  { name: 'Pending Agent', storage: { ...emptyManagedStorage, charged_bytes: 2048 * MIB, pending_keys: 1, pending_bytes: 256 * MIB }, expected: ['2 GiB', '256 MiB of 2 GiB charged (12.5%) on 1 key', 'None'] },
  { name: 'Unknown Agent', storage: { ...emptyManagedStorage, charged_bytes: 512 * MIB, unknown_keys: 1, unknown_bytes: 128 * MIB }, expected: ['512 MiB', '128 MiB of 512 MiB charged (25%) on 1 key', '128 MiB on 1 key'] },
  { name: 'Unsettled Agent', storage: unsettledManagedStorage, expected: unsettledExpected },
  { name: 'Empty Agent', storage: emptyManagedStorage, expected: ['0 B', 'None', 'None'] },
  { name: 'Zero Total Agent', storage: { ...emptyManagedStorage, pending_keys: 2, unknown_keys: 1 }, expected: ['0 B', '0 B of 0 B charged on 3 keys', '0 B on 1 key'] },
  { name: 'Local Agent', storage: null, expected: 'local' },
  // A workspace that was never measured reads Unknown; its managed charges are the engine's own and stay real.
  { name: 'Unmeasured Agent', storage: unsettledManagedStorage, expected: unsettledExpected, workspace: { ...template.workspace, measured_at: null } },
]
const card = (page, name) => page.getByRole('article', { name, exact: true })
const field = (page, name, label) => card(page, name).getByRole('term').getByText(label, { exact: true }).locator('xpath=following-sibling::dd[1]')
async function expectStorage(page, name, expected) {
  if (expected === 'local') {
    await expect(field(page, name, 'Managed storage')).toHaveText('Local storage')
    await expect(card(page, name).getByText('Managed storage charged', { exact: true })).toHaveCount(0)
    return
  }
  const [charged, pending, unknown] = expected
  await expect(field(page, name, 'Managed storage charged')).toHaveText(charged)
  await expect(field(page, name, 'Pending storage charges')).toHaveText(pending)
  await expect(field(page, name, 'Of which unknown outcome')).toHaveText(unknown)
}
const json = (route, value, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })
function runtimeHandler(mode) {
  return async (route, url) => {
    if (!url.pathname.endsWith('/runtime')) return false
    const next = url.searchParams.has('cursor')
    const value = mode === 'empty' ? { ...runtimePage, items: [] }
      : mode === 'unavailable' ? { ...runtimePage, observation_available: false, items: runtimePage.items.map(agent => ({ ...agent, observation: { state: 'unavailable' }, workspace: null, managed_storage: unsettledManagedStorage })) }
      : mode === 'storage' ? { ...runtimePage, items: storageCases.map(({ name, storage, workspace }, index) => ({ ...template, name, managed_storage: storage, workspace: workspace ?? template.workspace,
        agent_id: `66666666-6666-4666-8666-${String(index).padStart(12, '0')}` })) }
      : { ...runtimePage, items: runtimePage.items.map(agent => ({ ...agent, name: next ? 'Second Agent' : 'Synthetic Agent',
        workspace: { ...agent.workspace, used_bytes: next ? 1 : 0 },
        managed_storage: next ? { ...emptyManagedStorage, charged_bytes: 2048 * MIB, pending_keys: 1, pending_bytes: 256 * MIB } : unsettledManagedStorage,
        runtime_loss: { reason: 'container_stopped', detected_at: '2026-11-15T03:00:00Z' },
        start: { operation_id: company.id, state: 'pending', attempts: 2, last_attempt_at: '2026-11-15T03:00:00Z', next_retry_at: '2026-11-15T04:01:00Z', last_failure_code: 'capacity_exceeded' },
      })), next_cursor: next ? null : 'opaque/next +?=' }
    await json(route, value)
    return true
  }
}

try {
  for (const width of [1440, 390, 1920]) for (const theme of ['light', 'dark']) {
    const mobile = width === 390
    const suffix = `${width}-${theme}`
    for (const mode of ['populated', 'empty', 'unavailable', 'storage']) {
      await harness.scenario(`${mode}-${suffix}`, { mobile, theme, width }, async (page, state, base) => {
        state.handle = runtimeHandler(mode)
        await page.goto(`${base}companies/${company.id}`)
        await expect(page.getByText('Agents on first page', { exact: true })).toBeVisible()
        await harness.capture(page, `detail-${mode}-${suffix}-after`)
        await page.getByRole('link', { name: 'Runtime inventory', exact: true }).click()
        await expect(page).toHaveURL(`${base}companies/${company.id}/runtimes`)
        await expect(page.getByRole('heading', { name: 'Runtime inventory' })).toBeVisible()
        if (mode === 'empty') await expect(page.getByText('No agent runtimes on this page. Refresh to check for new agents.')).toBeVisible()
        else if (mode === 'unavailable') {
          await expect(page.getByText('Docker observations are unavailable.', { exact: false })).toBeVisible()
          await expect(page.getByText('Observation unavailable', { exact: true })).toBeVisible()
          await expect(page.getByText('Unknown', { exact: true }).first()).toBeVisible()
          // Neither the Docker outage nor a workspace that was never recorded touches the engine's storage charges.
          await expect(field(page, 'Synthetic Agent', 'Workspace used / limit')).toHaveText('Unknown')
          await expectStorage(page, 'Synthetic Agent', unsettledExpected)
        } else if (mode === 'storage') {
          for (const { name, expected } of storageCases) await expectStorage(page, name, expected)
          await expect(field(page, 'Unmeasured Agent', 'Workspace used / limit')).toHaveText('Unknown / 1 GiB')
          await expect(field(page, 'Local Agent', 'Workspace used / limit')).toHaveText('0 B / 1 GiB')
          await expect(page.getByText(/NaN|Infinity|undefined/)).toHaveCount(0)
        } else {
          await expect(page.getByRole('heading', { name: 'Synthetic Agent' })).toBeVisible()
          await expect(page.getByText('Restarts since last start')).toBeVisible()
          await expect(page.getByText('capacity_exceeded')).toBeVisible()
          await expect(page.getByText('0 B / 1 GiB', { exact: true })).toBeVisible()
          await expectStorage(page, 'Synthetic Agent', unsettledExpected)
        }
        await harness.capture(page, `runtime-${mode}-${suffix}-after`)
        if (mode === 'populated') {
          await page.getByRole('button', { name: 'Next page', exact: true }).click()
          await expect(page.getByRole('heading', { name: 'Second Agent' })).toBeVisible()
          await expect(page.getByText('1 B / 1 GiB', { exact: true })).toBeVisible()
          await expect(page.getByRole('button', { name: 'Next page', exact: true })).toBeDisabled()
          // The second page shows only its own charges; none of the first page's carry over.
          await expectStorage(page, 'Second Agent', ['2 GiB', '256 MiB of 2 GiB charged (12.5%) on 1 key', 'None'])
          await expect(page.getByText('on 5 keys')).toHaveCount(0)
          await harness.capture(page, `runtime-paging-${suffix}-after`)
          await page.getByRole('button', { name: 'Previous page', exact: true }).click()
          await expect(page.getByRole('heading', { name: 'Synthetic Agent' })).toBeVisible()
          await expectStorage(page, 'Synthetic Agent', unsettledExpected)
          await expect(page.getByText('on 1 key', { exact: false })).toHaveCount(0)
        }
      })
    }
    await harness.scenario(`company-switch-${suffix}`, { mobile, theme, width }, async (page, state, base) => {
      const other = { ...company, id: '44444444-4444-4444-8444-444444444444', name: 'Second Company', slug: 'second-company' }
      const gate = Promise.withResolvers()
      state.handle = async (route, url) => {
        const owner = url.pathname.includes(other.id) ? other : state.company
        if (url.pathname.endsWith('/stats')) { await json(route, owner); return true }
        if (!url.pathname.endsWith('/runtime')) return false
        if (owner === other) await gate.promise
        await json(route, { ...runtimePage, company_id: owner.id, items: runtimePage.items.map(agent => owner === other
          ? { ...agent, agent_id: '55555555-5555-4555-8555-555555555555', name: 'Other Agent', managed_storage: { ...emptyManagedStorage, charged_bytes: 4096 * MIB, unknown_keys: 1, unknown_bytes: 1024 * MIB } }
          : { ...agent, managed_storage: unsettledManagedStorage }) })
        return true
      }
      try {
        await page.goto(`${base}companies/${company.id}/runtimes`)
        await expectStorage(page, 'Synthetic Agent', unsettledExpected)
        // An in-app switch keeps the session's query cache, so a leaked key would show the first company's charges.
        await page.evaluate(path => { history.pushState(null, '', path); dispatchEvent(new PopStateEvent('popstate')) }, `/companies/${other.id}/runtimes`)
        await expect(page.getByRole('heading', { name: 'Second Company', exact: true })).toBeVisible()
        await expect(page.getByText('Loading runtime inventory...')).toBeVisible()
        await expect(card(page, 'Synthetic Agent')).toHaveCount(0)
        await expect(page.getByText('on 5 keys')).toHaveCount(0)
        gate.resolve()
        await expectStorage(page, 'Other Agent', ['4 GiB', '1 GiB of 4 GiB charged (25%) on 1 key', '1 GiB on 1 key'])
        await expect(page.getByText('on 5 keys')).toHaveCount(0)
        await page.goBack()
        await expect(page.getByRole('heading', { name: 'Synthetic Company', exact: true })).toBeVisible()
        await expectStorage(page, 'Synthetic Agent', unsettledExpected)
        await expect(card(page, 'Other Agent')).toHaveCount(0)
        await harness.capture(page, `runtime-switch-${suffix}-after`)
      } finally { gate.resolve() }
    })
    await harness.scenario(`tier-conflict-${suffix}`, { mobile, theme, width }, async (page, state, base) => {
      let conflicted = false
      let applied = false
      state.handle = async (route, url) => {
        if (await runtimeHandler('empty')(route, url)) return true
        if (url.pathname.endsWith('/tier/preview')) {
          assert.deepEqual(route.request().postDataJSON(), { target_tier: 'pro' })
          await json(route, { ...tierPreview, current_tier: state.company.tier })
          return true
        }
        if (url.pathname.endsWith('/tier')) {
          const body = route.request().postDataJSON()
          if (!conflicted) {
            assert.deepEqual(body, { target_tier: 'pro', expected_tier: 'max' })
            conflicted = true
            state.company.tier = 'ultra'
            await json(route, { detail: { code: 'company_tier_changed', message: 'Company tier changed' } }, 409)
          } else {
            assert.deepEqual(body, { target_tier: 'pro', expected_tier: 'ultra' })
            applied = true
            state.company.tier = 'pro'
            await json(route, { tenant_id: company.id, previous_tier: 'ultra', tier: 'pro', changed: true, closed_pressure_episodes: 2 })
          }
          return true
        }
        return false
      }
      await page.goto(`${base}companies/${company.id}`)
      await page.getByLabel('Target tier', { exact: true }).selectOption('pro')
      await page.getByRole('button', { name: 'Preview tier change', exact: true }).click()
      await expect(page.getByText('Tier change: MAX to PRO')).toBeVisible()
      await expect(page.getByRole('button', { name: 'Confirm tier change', exact: true })).toBeDisabled()
      await harness.capture(page, `detail-preview-${suffix}-after`)
      await page.getByLabel('I reviewed the tier impact for this company.').check()
      await page.getByRole('button', { name: 'Confirm tier change', exact: true }).click()
      await expect(page.getByLabel('Target tier', { exact: true })).toHaveValue('pro')
      await expect(page.getByText('Tier change: ULTRA to PRO')).toBeVisible()
      await expect(page.getByRole('button', { name: 'Confirm tier change', exact: true })).toBeDisabled()
      await expect(page.getByLabel('I reviewed the tier impact for this company.')).not.toBeChecked()
      await expect(page.getByText('The company tier changed. Review the refreshed preview before confirming again.')).toBeVisible()
      await harness.capture(page, `detail-conflict-${suffix}-after`)
      await page.getByLabel('I reviewed the tier impact for this company.').check()
      await page.getByRole('button', { name: 'Confirm tier change', exact: true }).click()
      await expect(page.getByLabel('I reviewed the tier impact for this company.')).toHaveCount(0)
      await expect(page.getByLabel('Target tier', { exact: true })).toHaveValue('pro')
      assert.equal(applied, true)
    })
    await harness.scenario(`desired-enable-${suffix}`, { mobile, theme, width }, async (page, state, base) => {
      state.handle = async (route, url) => {
        if (!url.pathname.endsWith('/toggle')) return false
        assert.deepEqual(route.request().postDataJSON(), { is_active: true })
        state.company.is_active = true
        await json(route, { ok: true, is_active: true, restored_members: 3, inactive_members: 4 })
        return true
      }
      await page.goto(`${base}companies`)
      await page.getByRole('button', { name: 'Enable Synthetic Company' }).click()
      await expect(page.getByText('Company enabled. 3 members restored; 4 remain inactive.')).toBeVisible()
      await expect(page.getByRole('button', { name: 'Disable Synthetic Company' })).toBeVisible()
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
      const path = `${harness.output}/desired-enable-${suffix}-after.png`
      await page.screenshot({ path, fullPage: true, animations: 'disabled' })
      harness.receipt.screenshots.push(path)
    })
    await harness.scenario(`system-tier-locked-${suffix}`, { mobile, theme, width }, async (page, state, base) => {
      state.company.is_system = true
      state.company.can_disable = false
      state.handle = runtimeHandler('empty')
      await page.goto(`${base}companies/${company.id}`)
      await expect(page.getByText('System company tiers are managed by the platform and cannot be changed here.')).toBeVisible()
      await expect(page.getByLabel('Target tier', { exact: true })).toHaveCount(0)
      await harness.capture(page, `detail-system-${suffix}-after`)
      await page.goto(`${base}companies`)
      await expect(page.getByRole('button', { name: 'Enable Synthetic Company' })).toBeDisabled()
    })
  }
  assert.equal(harness.receipt.requests.some(request => request.path.startsWith('/api/agents/')), false)
} finally { await harness.close() }
