import { expect, test } from '@playwright/test'

import { approvalRow, permissionsPath, prepareApprovals, type ApprovalOutcome } from './agent-approvals-fixture'

const approved = (index: number, execution_outcome: ApprovalOutcome) =>
  approvalRow(index, { status: 'approved', resolved_at: '2030-01-01T13:00:00.000Z', execution_outcome })

for (const width of [390, 1440]) {
  for (const colorScheme of ['light', 'dark'] as const) {
    test.describe(`${width} ${colorScheme}`, () => {
      test.use({ viewport: { width, height: 900 }, isMobile: width === 390, hasTouch: width === 390, deviceScaleFactor: width === 390 ? 3 : 1, colorScheme, reducedMotion: 'reduce' })
      test('approval history keeps every stored outcome readable without sideways scrolling', async ({ page }, testInfo) => {
        // Given
        const long = approvalRow(1, { action_type: `send_external_message_${'long-unbroken-action-type'.repeat(6)}` })
        const rows = [
          approvalRow(0), long, approved(2, 'succeeded'), approved(3, 'failed'), approved(4, 'not_dispatched'), approved(5, 'unknown'),
          approved(6, null), approvalRow(7, { status: 'rejected', resolved_at: '2030-01-01T13:00:00.000Z' }),
        ]
        const fake = await prepareApprovals(page, rows)
        await page.goto(permissionsPath())
        // When
        await page.getByLabel('Approval status', { exact: true }).selectOption('all')
        // Then
        const history = page.getByRole('list', { name: 'Approval requests' })
        await expect(history.getByRole('listitem')).toHaveCount(8)
        await expect(history.getByText('Outcome unknown')).toHaveCount(2)
        await expect(history.getByRole('button', { name: 'Approve', exact: true })).toHaveCount(2)
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
        expect(await history.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true)
        await page.getByRole('heading', { name: 'Approvals', exact: true }).evaluate((node) => node.scrollIntoView({ block: 'center' }))
        await page.screenshot({ path: testInfo.outputPath('approvals.png') })
        await page.getByRole('navigation', { name: 'Approval pages' }).scrollIntoViewIfNeeded()
        await page.screenshot({ path: testInfo.outputPath('approvals-end.png') })
        await page.getByRole('button', { name: 'Approve', exact: true }).first().focus()
        await expect(page.getByRole('button', { name: 'Approve', exact: true }).first()).toBeFocused()
        await page.screenshot({ path: testInfo.outputPath('approvals-focus.png') })
        fake.clean()
      })
    })
  }
}
