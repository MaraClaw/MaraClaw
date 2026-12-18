import assert from 'node:assert/strict'
import { expect } from '@playwright/test'
import { TenantEmailTestBusyError, TenantEmailTestUnconfirmedError } from '../src/lib/tenant-email-api.ts'
import { vietnamese } from '../src/lib/translations.ts'
import { capacityRefusal, createEmailHarness, tenantA, tenantB } from './tenant-email-browser-harness.mjs'

async function replaceMembership(page, state, tenant) {
  state.user = { ...state.user, tenant_id: tenant }
  await page.evaluate(() => {
    localStorage.setItem('maraclaw-admin-token', 'replacement-synthetic-token')
    window.dispatchEvent(new StorageEvent('storage', { key: 'maraclaw-admin-token', newValue: 'replacement-synthetic-token', storageArea: localStorage }))
  })
}

const harness = await createEmailHarness()
try {
  for (const width of [390, 1440, 1920]) for (const scheme of ['light', 'dark']) {
    const getGate = Promise.withResolvers()
    await harness.scenario({ name: `${width}-${scheme}-after`, width, scheme, getGate, getStatus: 503 }, async (page, state, capture) => {
      const section = page.getByRole('region', { name: 'Organization SMTP', exact: true })
      const errors = page.locator('[data-sonner-toast][data-type="error"]')
      // Given: a genesis PA is restricted to its own MaraClaw membership, without a picker.
      await expect(section.getByRole('combobox')).toHaveCount(0)
      await expect(section.getByText('Loading SMTP settings…', { exact: true })).toBeVisible()
      await capture('loading')
      getGate.resolve()
      await expect(errors).toHaveCount(1)
      await capture('load-error')
      state.getGate = null; state.getStatus = 200
      await section.getByRole('button', { name: 'Retry loading SMTP settings' }).click()
      const sender = section.getByLabel('Sender email address', { exact: true })
      const name = section.getByLabel('Sender name', { exact: true })
      const password = section.getByLabel('SMTP password', { exact: true })
      const save = section.getByRole('button', { name: 'Save SMTP settings', exact: true })
      await expect(sender).toHaveValue('mail@example.test')
      await expect(password).toHaveValue('')
      await expect(section.getByText(/Your organization: MaraClaw/)).toBeVisible()
      assert.deepEqual(await page.locator('main').getByRole('heading', { name: /^(Settings|Organization SMTP|Transfer fee and instructions|Session)$/ }).allTextContents(), ['Settings', 'Organization SMTP', 'Transfer fee and instructions', 'Session'])
      await page.locator('main').evaluate((element) => { element.scrollTop = 0 })
      await capture('top')
      await page.locator('main').evaluate((element) => { element.scrollTop = element.scrollHeight })
      await capture('end')
      await save.scrollIntoViewIfNeeded(); await capture('smtp-actions')
      await sender.fill('not-an-email'); await save.click()
      await expect(sender).toBeFocused(); await expect(sender).toHaveAttribute('aria-invalid', 'true')
      assert.equal(state.requests.filter(({ method }) => method === 'PUT').length, 0)
      await capture('validation')
      await sender.fill('new@example.test'); await name.fill('Updated sender'); await password.fill('synthetic-only-secret')
      state.putStatus = 422; state.putGate = Promise.withResolvers()
      // When: duplicate submits race before React paints pending state.
      await save.evaluate((button) => { button.click(); button.click() })
      await expect(section.getByRole('button', { name: 'Saving SMTP settings…' })).toBeDisabled()
      await expect(sender).toBeDisabled(); await expect(password).toBeDisabled()
      assert.equal(state.requests.filter(({ method }) => method === 'PUT').length, 1)
      await capture('save-pending')
      state.putGate.resolve()
      // Then: failure retains the local draft; success clears plaintext and persists across reload.
      await expect(errors.filter({ hasText: '(422)' })).toHaveCount(1)
      await expect(name).toHaveValue('Updated sender'); await expect(password).toHaveValue('synthetic-only-secret')
      await capture('save-error')
      state.putStatus = 200; state.putGate = null
      await save.click()
      await expect(section.getByRole('status')).toContainText('SMTP settings saved.')
      await expect(password).toHaveValue('')
      await capture('save-success')
      await page.reload()
      await expect(sender).toHaveValue('new@example.test'); await expect(password).toHaveValue('')
      await name.fill('Unsaved draft')
      await section.getByRole('button', { name: 'Send test email', exact: true }).click()
      await expect(section.getByRole('status')).toContainText('operator@example.test')
      const sent = state.requests.find(({ method }) => method === 'POST')
      assert.equal(sent.tenant, tenantA); assert.equal(sent.body, null)
      assert.equal(state.configs[tenantA].from_name, 'Updated sender')
      await capture('test-success')
      state.testStatus = 503
      await section.getByRole('button', { name: 'Send test email', exact: true }).click()
      await expect(errors.filter({ hasText: '(503)' })).toHaveCount(1)
      await capture('test-error')
      // Given: the engine refuses a test before it starts because test capacity is full, and the form holds unsaved edits.
      await name.fill('Unsaved busy draft'); await password.fill('busy-synthetic-secret')
      const fieldValues = () => section.locator('input').evaluateAll((inputs) => inputs.map((input) => input.type === 'checkbox' ? input.checked : input.value))
      const draft = await fieldValues()
      const tests = () => state.requests.filter(({ method }) => method === 'POST').length
      const before = tests()
      const busy = page.locator('[data-sonner-toast]').filter({ hasText: /service is busy/ })
      state.testStatus = 503; state.testDetail = capacityRefusal; state.putGate = Promise.withResolvers()
      // When: duplicate clicks race before React paints pending state.
      await section.getByRole('button', { name: 'Send test email', exact: true }).evaluate((button) => { button.click(); button.click() })
      await expect(section.getByRole('button', { name: 'Sending test email…' })).toBeDisabled()
      await expect.poll(tests).toBe(before + 1)
      state.putGate.resolve(); state.putGate = null
      // Then: one distinct busy message without the raw detail, no resend and every field kept.
      await expect(busy).toHaveCount(1)
      await expect(busy).not.toContainText('could not be sent')
      await expect(page.locator('[data-sonner-toast]').filter({ hasText: capacityRefusal })).toHaveCount(0)
      assert.deepEqual(await fieldValues(), draft)
      assert.equal(tests(), before + 1)
      await capture('test-busy')
      // And: only an explicit second click asks again.
      state.testStatus = 200; state.testDetail = null
      await section.getByRole('button', { name: 'Send test email', exact: true }).click()
      await expect(section.getByRole('status')).toContainText('operator@example.test')
      assert.equal(tests(), before + 2)
      assert.deepEqual(await fieldValues(), draft)
      await section.getByLabel('Enable organization SMTP', { exact: true }).uncheck()
      await save.click()
      await expect(section.getByText(/Organization email delivery is off\. Save and enable/)).toBeVisible()
      state.testStatus = 200
      await section.getByRole('button', { name: 'Send test email', exact: true }).click()
      await expect(section.getByRole('status')).toContainText('operator@example.test')
      assert.equal(state.configs[tenantA].enabled, false)
      assert.equal(state.configs[tenantA].effective_source, 'none')
      await capture('disabled')
      page.once('dialog', (dialog) => { assert.match(dialog.message(), /delivery will stop/); return dialog.dismiss() })
      await section.getByRole('button', { name: 'Remove SMTP configuration' }).click()
      assert.equal(state.requests.filter(({ method }) => method === 'DELETE').length, 0)
      page.once('dialog', (dialog) => dialog.accept())
      await section.getByRole('button', { name: 'Remove SMTP configuration' }).click()
      await expect(section.getByRole('status')).toContainText('configuration removed')
      await expect(sender).toHaveValue(''); await expect(name).toHaveValue(''); await expect(password).toHaveValue('')
      await expect(section.getByLabel('SMTP port', { exact: true })).toHaveValue('465')
      await expect(section.getByLabel('Timeout (seconds)', { exact: true })).toHaveValue('15')
      await expect(section.getByLabel('Use implicit TLS (SSL)', { exact: true })).toBeChecked()
      assert.equal(state.configs[tenantA].has_password, false)
      assert.equal(state.configs[tenantA].effective_source, 'none')
      assert.ok(state.requests.every(({ tenant }) => tenant === tenantA))
      assert.ok(state.auxiliaryRequests.every((path) => path === `/api/tenants/${tenantA}`))
      await capture('removed')
    })
  }
  for (const [name, user] of [
    ['additional-oa', { role: 'org_admin', is_platform_admin: false, is_genesis: false }],
    ['additional-pa', { is_genesis: false }],
    ['missing-genesis', { is_genesis: undefined }],
    ['missing-tenant', { tenant_id: null }],
    ['inactive', { is_active: false }],
    ['nonadmin-with-platform-flag', { role: 'member' }],
  ]) await harness.scenario({ name, user }, async (page, state, capture) => {
    // Given / When: a disallowed membership opens Settings.
    await expect(page.getByRole('heading', { name: 'Session', exact: true })).toBeVisible()
    // Then: hide the entire card and issue no SMTP, tenant or company request.
    await expect(page.getByRole('region', { name: 'Organization SMTP', exact: true })).toHaveCount(0)
    assert.equal(state.requests.length, 0); assert.equal(state.auxiliaryRequests.length, 0)
    await capture('hidden')
  })
  for (const role of ['org_admin', 'platform_admin']) await harness.scenario({ name: `forced-change-${role}`, user: { role, is_platform_admin: role === 'platform_admin', must_change_password: true } }, async (page, state, capture) => {
    // Given / When: an eligible genesis administrator must change their password.
    const section = page.getByRole('region', { name: 'Organization SMTP', exact: true })
    await expect(section.getByRole('link', { name: 'Change your password' })).toBeVisible()
    // Then
    await expect(section.getByRole('textbox')).toHaveCount(0); await expect(section.getByRole('button')).toHaveCount(0)
    assert.equal(state.requests.length, 0); assert.equal(state.auxiliaryRequests.length, 0)
    await capture('blocked')
  })
  for (const role of ['org_admin', 'platform_admin']) await harness.scenario({ name: `kabers-genesis-${role}`, user: { role, is_platform_admin: role === 'platform_admin', tenant_id: tenantB } }, async (page, state, capture) => {
    // Given: the genesis administrator belongs to KABERs, not MaraClaw.
    const section = page.getByRole('region', { name: 'Organization SMTP', exact: true })
    await expect(section.getByText(/Your organization: KABERs/)).toBeVisible()
    await expect(section.getByRole('combobox')).toHaveCount(0)
    await expect(section.getByLabel('SMTP host', { exact: true })).toHaveValue('')
    await expect(section.getByLabel('Sender name', { exact: true })).toHaveValue('')
    // When
    await section.getByRole('button', { name: 'Save SMTP settings', exact: true }).click()
    // Then
    await expect(section.getByRole('status')).toContainText('saved')
    assert.ok(state.requests.every(({ tenant }) => tenant === tenantB))
    assert.ok(state.auxiliaryRequests.includes(`/api/tenants/${tenantB}`))
    assert.ok(state.auxiliaryRequests.every((path) => path === '/api/tenants/me' || path === `/api/tenants/${tenantB}`))
    assert.equal('password' in state.requests.find(({ method }) => method === 'PUT').body, false)
    assert.equal(state.requests.find(({ method }) => method === 'PUT').body.from_name, '')
    await capture('own-only')
  })
  await harness.scenario({ name: 'genesis-oa-mobile-keyboard', width: 390, user: { role: 'org_admin', is_platform_admin: false } }, async (page, state, capture) => {
    // Given
    const section = page.getByRole('region', { name: 'Organization SMTP', exact: true })
    await expect(section.getByText(/Your organization: MaraClaw/)).toBeVisible()
    const sender = section.getByLabel('Sender email address', { exact: true })
    await sender.focus()
    // When
    await page.keyboard.press('Tab')
    // Then
    await expect(section.getByLabel('Sender name', { exact: true })).toBeFocused()
    await expect(sender).toHaveAttribute('inputmode', 'email')
    await expect(section.getByLabel('SMTP port', { exact: true })).toHaveAttribute('inputmode', 'numeric')
    assert.ok(state.requests.every(({ tenant }) => tenant === tenantA))
    await capture('keyboard-focus')
  })
  await harness.scenario({ name: 'busy-vietnamese', width: 390, language: 'vi' }, async (page, state, capture) => {
    // Given: a Vietnamese-language admin whose test is refused because capacity is full.
    const section = page.getByRole('region', { name: vietnamese['Organization SMTP'], exact: true })
    await expect(section.getByLabel(vietnamese['SMTP host'], { exact: true })).toHaveValue('smtp.example.test')
    state.testStatus = 503; state.testDetail = capacityRefusal
    // When
    await section.getByRole('button', { name: vietnamese['Send test email'], exact: true }).click()
    // Then: the Vietnamese busy copy shows once, the English copy and the raw detail never do, and the host draft is kept.
    const toasts = page.locator('[data-sonner-toast]')
    await expect(toasts.filter({ hasText: vietnamese[new TenantEmailTestBusyError().key] })).toHaveCount(1)
    await expect(toasts.filter({ hasText: /service is busy/ })).toHaveCount(0)
    await expect(toasts.filter({ hasText: capacityRefusal })).toHaveCount(0)
    await expect(section.getByLabel(vietnamese['SMTP host'], { exact: true })).toHaveValue('smtp.example.test')
    assert.equal(state.requests.filter(({ method }) => method === 'POST').length, 1)
    await capture('busy')
  })
  const handoffUnknown = 'The test email may have been delivered, but the mail server did not confirm it. Check your administrator inbox before testing again.'
  for (const language of ['en', 'vi']) await harness.scenario({ name: `unconfirmed-${language}`, width: 390, language }, async (page, state, capture) => {
    // Given: the engine began the handoff and answered 502 without a verdict, and the form holds an unsaved edit.
    const copy = (key) => language === 'vi' ? vietnamese[key] : key
    const section = page.getByRole('region', { name: copy('Organization SMTP'), exact: true })
    const host = section.getByLabel(copy('SMTP host'), { exact: true })
    const send = section.getByRole('button', { name: copy('Send test email'), exact: true })
    const toasts = page.locator('[data-sonner-toast]')
    const tests = () => state.requests.filter(({ method }) => method === 'POST').length
    await expect(host).toHaveValue('smtp.example.test')
    await host.fill('unsaved.example.test')
    state.testStatus = 502; state.testDetail = handoffUnknown; state.putGate = Promise.withResolvers()
    // When: duplicate clicks race before React paints pending state.
    await send.evaluate((button) => { button.click(); button.click() })
    await expect(section.getByRole('button', { name: copy('Sending test email…') })).toBeDisabled()
    await expect.poll(tests).toBe(1)
    state.putGate.resolve(); state.putGate = null
    // Then: one distinct unconfirmed-delivery message, neither the raw detail nor the generic failure, no resend and the draft kept.
    await expect(toasts.filter({ hasText: copy(new TenantEmailTestUnconfirmedError().key) })).toHaveCount(1)
    await expect(toasts.filter({ hasText: handoffUnknown })).toHaveCount(0)
    await expect(toasts.filter({ hasText: /\(502\)/ })).toHaveCount(0)
    await expect(toasts.filter({ hasText: copy(new TenantEmailTestBusyError().key) })).toHaveCount(0)
    await expect(host).toHaveValue('unsaved.example.test')
    await expect(send).toBeEnabled()
    assert.equal(tests(), 1)
    await capture('unconfirmed')
  })
  for (const operation of ['save', 'read', 'test']) await harness.scenario({ name: `membership-change-${operation}`, getGate: operation === 'read' ? Promise.withResolvers() : null }, async (page, state, capture) => {
    // Given: the outgoing membership has an operation in flight.
    const section = page.getByRole('region', { name: 'Organization SMTP', exact: true })
    if (operation === 'save') {
      await section.getByLabel('Sender name', { exact: true }).fill('Outgoing membership draft')
      await section.getByLabel('SMTP password', { exact: true }).fill('outgoing-synthetic-secret')
      state.putGate = Promise.withResolvers()
      await section.getByRole('button', { name: 'Save SMTP settings', exact: true }).click()
      await expect(section.getByRole('button', { name: 'Saving SMTP settings…' })).toBeDisabled()
    } else if (operation === 'test') {
      state.testStatus = 503; state.testDetail = capacityRefusal; state.putGate = Promise.withResolvers()
      await section.getByRole('button', { name: 'Send test email', exact: true }).click()
      await expect(section.getByRole('button', { name: 'Sending test email…' })).toBeDisabled()
    } else await expect(section.getByText('Loading SMTP settings…')).toBeVisible()
    const heldMethod = { save: 'PUT', read: 'GET', test: 'POST' }[operation]
    await expect.poll(() => state.requests.some(({ method }) => method === heldMethod)).toBe(true)
    const held = state.requests.find(({ method }) => method === heldMethod)
    state.getGate = null
    // When: a new authenticated own membership replaces the old session.
    await replaceMembership(page, state, tenantB)
    await expect(section.getByText(/Your organization: KABERs/)).toBeVisible()
    held.gate.resolve(); await held.delivered.promise
    // Then: old values, plaintext and late status cannot enter the new form.
    await expect(section.getByLabel('Sender name', { exact: true })).toHaveValue('')
    await expect(section.getByLabel('SMTP password', { exact: true })).toHaveValue('')
    await expect(section.getByRole('status')).toBeEmpty()
    await capture('late-operation-isolated')
    if (operation === 'test') {
      // And: the new membership tests on its own while nothing of the retired refusal shows.
      state.testStatus = 200; state.testDetail = null
      await section.getByRole('button', { name: 'Send test email', exact: true }).click()
      await expect(section.getByRole('status')).toContainText('operator@example.test')
      await expect(page.locator('[data-sonner-toast]').filter({ hasText: /service is busy/ })).toHaveCount(0)
    }
  })
  await harness.scenario({ name: 'retired-smtp-session' }, async (page, state) => {
    // Given
    const section = page.getByRole('region', { name: 'Organization SMTP', exact: true })
    await section.getByLabel('Sender name', { exact: true }).fill('Pending logout')
    state.putGate = Promise.withResolvers()
    await section.getByRole('button', { name: 'Save SMTP settings', exact: true }).click()
    await expect(section.getByRole('button', { name: 'Saving SMTP settings…' })).toBeDisabled()
    // When
    await page.getByRole('main').getByRole('button', { name: 'Sign out', exact: true }).click()
    state.putGate.resolve(); await state.requests.find(({ method }) => method === 'PUT').delivered.promise
    // Then
    await expect(page).toHaveURL(/\/login$/)
    await expect(page.getByText('SMTP settings saved.', { exact: true })).toHaveCount(0)
  })
} finally { await harness.close() }
