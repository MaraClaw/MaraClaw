import { expect, test, type Page } from '@playwright/test'

import { LANGUAGE_STORAGE_KEY } from '../src/lib/i18n/translation'
import {
  manyDepartments, optionsPage, optionsRequest, orgDepartment, prepareOrgDepartments, siblingDepartment,
} from './org-departments-fixture'
import { defaultSoul, delayedAgent } from './session-fencing-fixture'

const newAgentPath = '/app/agents/new'
const teams = manyDepartments(45)
const everyDepartment = () => [orgDepartment, siblingDepartment, ...teams]
const team = (number: number) => teams[number - 1] ?? orgDepartment
const choices = (page: Page) => page.getByLabel('Department (required)')
const searchBox = (page: Page) => page.getByRole('searchbox', { name: 'Search departments', exact: true })
const loadMore = (page: Page) => page.getByRole('button', { name: 'Load more departments', exact: true })
const create = (page: Page) => page.getByRole('button', { name: 'Create', exact: true })
const body = (departments: readonly { readonly id: string }[]) => ({
  name: delayedAgent.name, role_description: '', permission_scope_type: 'custom',
  department_ids: departments.map((department) => department.id), permission_access_level: 'use', gogcli_enabled: true,
  soul: defaultSoul.replaceAll('{{agent_name}}', () => delayedAgent.name),
})

async function captureWrites(page: Page) {
  const writes: { method: string; body: unknown }[] = []
  await page.route('**/api/agents/', async (route) => {
    const request = route.request()
    if (request.method() === 'GET') return route.fallback()
    writes.push({ method: request.method(), body: request.postDataJSON() })
    await route.fulfill({ json: delayedAgent })
  })
  return writes
}

async function openDepartmentChoice(page: Page) {
  await page.goto(newAgentPath)
  await page.getByLabel('Name', { exact: true }).fill(delayedAgent.name)
  await page.getByLabel('Visibility').selectOption('department')
  await expect(choices(page)).toBeEnabled()
}

test('lists one page of departments, loads the next on request and sends the department chosen from it', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  const writes = await captureWrites(page)
  await openDepartmentChoice(page)
  await expect(choices(page).locator('option')).toHaveCount(21)
  // When
  await loadMore(page).click()
  await expect(choices(page).locator('option')).toHaveCount(41)
  await choices(page).selectOption({ label: 'Team 025' })
  await create(page).click()
  // Then
  await expect(page).toHaveURL(`/app/agents/${delayedAgent.id}/chat`)
  expect(writes).toEqual([{ method: 'POST', body: body([team(25)]) }])
  expect(state.optionPages).toEqual([optionsRequest(), optionsRequest('', 20)])
  expect(state.refusedOptionPages).toEqual([])
  expect([state.unpagedRequests, state.privilegedRequests]).toEqual([0, 0])
})

test('keeps the chosen department selected and sent through searches that no longer list it', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  const writes = await captureWrites(page)
  await openDepartmentChoice(page)
  await choices(page).selectOption({ label: 'Team 003' })
  // When
  await searchBox(page).fill('team 04')
  // Then
  await expect(choices(page).locator('option')).toHaveText([
    'Choose a department', 'Team 003', 'Team 040', 'Team 041', 'Team 042', 'Team 043', 'Team 044', 'Team 045',
  ])
  await expect(choices(page)).toHaveValue(team(3).id)
  await searchBox(page).fill('zzz')
  await expect(page.locator('#department-status')).toContainText('No org departments match “zzz”.')
  await expect(choices(page).locator('option')).toHaveText(['Choose a department', 'Team 003'])
  await expect(choices(page)).toHaveValue(team(3).id)
  await expect(create(page)).toBeEnabled()
  await expect(page.locator('#create-disabled-reason')).toHaveCount(0)
  await create(page).click()
  await expect(page).toHaveURL(`/app/agents/${delayedAgent.id}/chat`)
  expect(writes).toEqual([{ method: 'POST', body: body([team(3)]) }])
})

test('removes a persisted selection and asks for a department again', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  const writes = await captureWrites(page)
  await openDepartmentChoice(page)
  await choices(page).selectOption({ label: 'Team 003' })
  await searchBox(page).fill('team 04')
  await expect(choices(page).locator('option')).toHaveCount(8)
  // When
  await choices(page).selectOption('')
  // Then
  await expect(create(page)).toBeDisabled()
  await expect(choices(page).locator('option')).toHaveCount(7)
  await expect(choices(page)).toHaveValue('')
  await page.locator('form').dispatchEvent('submit')
  await expect(choices(page)).toBeFocused()
  expect(writes).toEqual([])
})

test('keeps an off-page selection and the search while the visibility leaves Department and returns', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  await openDepartmentChoice(page)
  await loadMore(page).click()
  await choices(page).selectOption({ label: 'Team 030' })
  await searchBox(page).fill('team 001')
  await expect(choices(page).locator('option')).toHaveText(['Choose a department', 'Team 030', 'Team 001'])
  // When
  await page.getByLabel('Visibility').selectOption('private')
  await page.getByLabel('Visibility').selectOption('department')
  // Then
  await expect(choices(page)).toHaveValue(team(30).id)
  await expect(searchBox(page)).toHaveValue('team 001')
  await expect(create(page)).toBeEnabled()
})

test('a response held for an earlier search never replaces the choices of the search that followed', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const handled = Promise.withResolvers<void>()
  await page.route('**/api/departments/options/page**', async (route) => {
    const url = new URL(route.request().url())
    if (url.searchParams.get('search') !== 'team 01') return route.fallback()
    requested.resolve()
    await release.promise
    await route.fulfill({ json: optionsPage(state.departments, url) ?? {} })
    handled.resolve()
  })
  await openDepartmentChoice(page)
  await searchBox(page).fill('team 01')
  await requested.promise
  try {
    // When
    await searchBox(page).fill('team 02')
    await expect(choices(page).locator('option')).toHaveCount(11)
    release.resolve()
    await handled.promise
    // Then
    await expect(choices(page).locator('option')).toHaveCount(11)
    await expect(choices(page).locator('option').nth(1)).toHaveText('Team 020')
    await expect(choices(page).locator('option', { hasText: 'Team 010' })).toHaveCount(0)
  } finally {
    release.resolve()
  }
})


const words = {
  en: {
    name: 'Name', visibility: 'Visibility', department: 'Department (required)', search: 'Search departments', create: 'Create',
    noMatch: 'No org departments match “zzz”.', changeSearch: 'Change or clear the search to continue.', choose: 'Choose a department.',
  },
  vi: {
    name: 'Tên', visibility: 'Khả năng hiển thị', department: 'Phòng ban (bắt buộc)', search: 'Tìm phòng ban', create: 'Tạo',
    noMatch: 'Không có phòng ban tổ chức nào khớp với “zzz”.', changeSearch: 'Thay đổi hoặc xóa từ khóa tìm kiếm để tiếp tục.',
    choose: 'Chọn một bộ phận.',
  },
} as const
const reason = (page: Page) => page.locator('#create-disabled-reason')

for (const locale of ['en', 'vi'] as const) {
  test(`asks to change or clear a search that matches no department while none is selected (${locale})`, async ({ page }) => {
    // Given
    const text = words[locale]
    const state = await prepareOrgDepartments(page)
    state.departments = everyDepartment()
    await page.addInitScript(([key, value]) => localStorage.setItem(key, value), [LANGUAGE_STORAGE_KEY, locale] as const)
    await page.goto(newAgentPath)
    await page.getByLabel(text.name, { exact: true }).fill(delayedAgent.name)
    await page.getByLabel(text.visibility).selectOption('department')
    const department = page.getByLabel(text.department)
    const search = page.getByRole('searchbox', { name: text.search, exact: true })
    const submit = page.getByRole('button', { name: text.create, exact: true })
    await expect(department).toBeEnabled()
    // When
    await search.fill('zzz')
    // Then
    await expect(page.locator('#department-status')).toHaveText(text.noMatch)
    await expect(department).toBeDisabled()
    await expect(submit).toBeDisabled()
    await expect(reason(page)).toHaveText(text.changeSearch)
    // When
    await search.fill('')
    // Then
    await expect(department).toBeEnabled()
    await expect(reason(page)).toHaveText(text.choose)
    await department.selectOption({ label: 'Team 001' })
    await expect(submit).toBeEnabled()
    await expect(reason(page)).toHaveCount(0)
  })
}

test('keeps asking to choose another visibility when no department exists at all', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = []
  await page.goto(newAgentPath)
  await page.getByLabel('Name', { exact: true }).fill(delayedAgent.name)
  // When
  await page.getByLabel('Visibility').selectOption('department')
  // Then
  await expect(page.locator('#department-status')).toContainText('No org departments yet')
  await expect(reason(page)).toHaveText('Choose another visibility to continue.')
})

async function countSubmissions(page: Page) {
  await page.locator('form').evaluate((form) => {
    const seen = { count: 0 }
    Object.assign(window, { formSubmissions: seen })
    form.addEventListener('submit', () => { seen.count++ })
  })
  return () => page.evaluate(() => (window as unknown as { formSubmissions: { count: number } }).formSubmissions.count)
}

test('Enter in the department search never submits the form and Create then sends the retained selection once', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  const writes = await captureWrites(page)
  await openDepartmentChoice(page)
  await loadMore(page).click()
  await choices(page).selectOption({ label: 'Team 030' })
  await searchBox(page).fill('team 04')
  await expect(choices(page).locator('option')).toHaveCount(8)
  const submissions = await countSubmissions(page)
  // When
  await searchBox(page).press('Enter')
  // Then
  expect(await submissions()).toBe(0)
  expect(writes).toEqual([])
  await expect(searchBox(page)).toHaveValue('team 04')
  await expect(create(page)).toBeEnabled()
  const composingEnterPrevented = await searchBox(page).evaluate((input) => {
    const event = new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true })
    input.dispatchEvent(event)
    return event.defaultPrevented
  })
  expect(composingEnterPrevented).toBe(true)
  // When
  await create(page).click()
  // Then
  await expect(page).toHaveURL(`/app/agents/${delayedAgent.id}/chat`)
  expect(writes).toEqual([{ method: 'POST', body: body([team(30)]) }])
})

test('still submits the form from Enter in another field', async ({ page }) => {
  // Given
  const state = await prepareOrgDepartments(page)
  state.departments = everyDepartment()
  const writes = await captureWrites(page)
  await openDepartmentChoice(page)
  await choices(page).selectOption({ label: 'Team 003' })
  // When
  await page.getByLabel('Name', { exact: true }).press('Enter')
  // Then
  await expect(page).toHaveURL(`/app/agents/${delayedAgent.id}/chat`)
  expect(writes).toEqual([{ method: 'POST', body: body([team(3)]) }])
})
