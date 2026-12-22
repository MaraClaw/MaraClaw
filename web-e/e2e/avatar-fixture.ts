import { expect, type Locator, type Page } from '@playwright/test'

/** A real 48 x 32 PNG: wider than tall, so an editor has a horizontal position to choose. */
export const avatarImage = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAADAAAAAgCAIAAADbtmxLAAAARElEQVR42u3OMQEAEBQAUb+IWSZJJJFECGGEUMD+B+/Gm160vsurWk7KDyAgoP9AAwgICCgZNIGAgICSQQsICAgoFXQBPO3VQbtiEVIAAAAASUVORK5CYII=', 'base64')

export const avatarUrl = (n: number) => `/api/avatars/00000000-0000-4000-a000-${String(n).padStart(12, '0')}`

/** One of the engine's own drawings. */
export const builtinAvatarUrl = (name: string) => `/api/avatars/builtin/${name}`

export async function serveAvatarImages(page: Page) {
  await page.route(/\/api\/avatars\/(?:00000000-|builtin\/)[^/]*$/, (route) => route.fulfill({ contentType: 'image/png', body: avatarImage }))
}

/** The owner's image is drawn inside `row`, loaded from its own address. */
export async function expectAvatarImage(row: Locator, src: string) {
  const image = row.locator(`img[src="${src}"]`)
  await image.scrollIntoViewIfNeeded()
  await expect(image).toBeVisible()
  await expect.poll(() => image.evaluate((element) => element instanceof HTMLImageElement ? element.naturalWidth : 0)).toBeGreaterThan(0)
}

/** The initials stand in for an image inside `row`, and no image is drawn there. */
export async function expectAvatarInitials(row: Locator, initials: string) {
  await expect(row.locator('span[aria-hidden="true"]').getByText(initials, { exact: true })).toBeVisible()
  await expect(row.locator('img')).toHaveCount(0)
}
