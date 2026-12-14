// Run from web-a: ORGANIZATION_ADMISSIONS_ARTIFACTS=<persistent directory> BROWSER_SKILL_ROOT=<browser skill> node tests/organization-admissions.browser.mjs
// QA_MODE=before captures the unchanged UI with the same synthetic payloads.
import { button, enabledButton, exact, runBrowser, visible } from './organization-admission-harness.browser.mjs'
import { bounded, listPath, responseBarrier, uuid } from './organization-admission-fixture.browser.mjs'

await runBrowser(async ({ scenario, capture, verify, receipt }) => {
  if (receipt.mode !== 'before') await scenario({ width: 1440, theme: 'light' }, async (page, state) => {
    const review = (id) => page.locator(`button[aria-label="Review request from founder-${id}@example.test"]`)
    const filter = page.locator('main select')
    await visible(review(1))
    await filter.selectOption('approved')
    await visible(review(5))
    for (const [status, id, action] of [['pending', 1, 'Reject request'], ['approved', 5, 'Retry credentials email']]) {
      const reads = () => state.calls.filter((call) => call.path === listPath && call.params.status === status).length
      const previous = reads()
      await page.evaluate(() => window.dispatchEvent(new Event('offline')))
      await filter.selectOption(status)
      await review(id).click()
      await visible(button(page, action))
      verify(`${status}: re-entry is using cached rows while offline`, reads(), previous)
      verify(`${action} cannot act on a paused refresh`, await button(page, action).isDisabled())
      if (status === 'pending') verify('confirmation is disabled while offline', await page.locator('main input[type="checkbox"]').isDisabled())
      const resumed = responseBarrier(state, (call) => call.path === listPath && call.params.status === status)
      await page.evaluate(() => window.dispatchEvent(new Event('online')))
      await bounded(resumed.entered)
      verify(`${action} waits for the resumed read`, await button(page, action).isDisabled())
      resumed.release()
      await visible(enabledButton(page, action))
      await button(page, 'Back to requests').click()
    }
    verify('reconnection never queued a mutation', state.calls.filter((call) => call.method === 'POST').length, 0)
  })
  if (receipt.mode !== 'before') await scenario({ width: 1440, theme: 'light', poll: true }, async (page, state) => {
    const review = (number) => page.locator(`button[aria-label="Review request from founder-${number}@example.test"]`)
    const poll = async (status) => {
      const held = responseBarrier(state, (call) => call.path === listPath && call.params.status === status)
      await page.evaluate(() => window.runAdmissionPoll())
      await bounded(held.entered)
      return held
    }
    await visible(review(1))
    const stale = await poll('pending')
    await page.locator('main select').selectOption('approved')
    await visible(review(5))
    stale.release()
    await bounded(stale.completed)
    await review(5).click()
    await visible(enabledButton(page, 'Retry credentials email'))
    // Newly approved requests displace the selected row from this page.
    for (let id = 100; id < 150; id++) {
      state.arrive(id, `New applicant ${id}`)
      state.rows.at(-1).created_at = '2026-11-02T07:00:00Z'
      state.decideElsewhere(id)
    }
    const refresh = await poll('approved')
    await visible(page.locator('[role="status"]').filter({ hasText: 'Refreshing request status' }))
    refresh.release()
    await page.locator('[role="status"]').filter({ hasText: 'Refreshing request status' }).waitFor({ state: 'detached' })
    verify('a removed request cannot retry its credentials email', await button(page, 'Retry credentials email').isDisabled())
    await button(page, 'Back to requests').click()
    await page.locator('main select').selectOption('pending')
    await visible(review(1))
    await review(1).click()
    await page.locator('main input[type="checkbox"]').check()
    await visible(enabledButton(page, 'Approve request'))
    state.decideElsewhere(1)
    const pending = await poll('pending')
    await visible(page.locator('[role="status"]').filter({ hasText: 'Refreshing request status' }))
    pending.release()
    await page.locator('[role="status"]').filter({ hasText: 'Refreshing request status' }).waitFor({ state: 'detached' })
    verify('a removed selection cannot submit the old confirmation', await page.evaluate(() => [...document.querySelectorAll('main form button, main form textarea, main form input')].every((el) => el.disabled)))
    verify('neither poll made a decision or retried an email', state.calls.filter((call) => call.method === 'POST').length, 0)
    await capture(page, state, 'removed-by-poll')
  })
  for (const width of [390, 1440]) for (const theme of ['light', 'dark']) await scenario({ width, theme }, async (page, state) => {
    const review = (number) => page.locator(`button[aria-label="Review request from founder-${number}@example.test"]`)
    const errorToast = (message) => page.locator('[data-sonner-toast][data-type="error"] [data-title]').filter({ hasText: exact(message) })
    await visible(review(1)); await capture(page, state, 'queue')
    if (receipt.mode !== 'before') {
      verify('queue displays organization name', await page.evaluate(() => document.querySelector('main li h2')?.textContent), 'Synthetic International Operations')
      verify('queue displays explicit legacy name absence', await page.evaluate(() => [...document.querySelectorAll('main li h2')].some((heading) => heading.textContent === 'Organization name not provided')))
      verify('a short queue has nowhere to go', await page.evaluate(() => [...document.querySelectorAll('nav[aria-label="Organization admission pages"] button')].map((el) => el.disabled)), [true, true, true])
      await page.locator('main select').selectOption('approved')
      await visible(review(3))
      verify('a filter reads its own head, without a position or an offset', state.calls.filter((call) => call.path === listPath).at(-1).params, { status: 'approved', limit: '50' })
      await page.locator('main select').selectOption('pending'); await visible(review(1))
    }
    await review(1).focus(); await review(1).press('Enter')
    await visible(button(page, 'Back to requests')); await capture(page, state, 'detail')
    if (receipt.mode !== 'before') {
      verify('submitted organization is detail heading', await page.evaluate(() => document.querySelector('main [data-slot="card-header"] h2')?.textContent), 'Synthetic International Operations')
      verify('applicant email remains visible', await page.evaluate(() => document.querySelector('main')?.textContent.includes('founder-1@example.test')))
      verify('detail heading receives keyboard focus', await page.evaluate(() => document.activeElement === document.querySelector('main [data-slot="card-header"] h2')))
      verify('new quote renders its per-account cap', await page.evaluate(() => [...document.querySelectorAll('main dl > div')].map((field) => [field.querySelector('dt')?.textContent, field.querySelector('dd')?.textContent]).find(([label]) => label === 'Maximum agents per account')), ['Maximum agents per account', '3'])
    }
    await button(page, 'Back to requests').click(); await visible(review(2)); await review(2).click()
    await visible(button(page, 'Approve request')); await capture(page, state, 'legacy')
    if (receipt.mode !== 'before') {
      verify('legacy detail names absence', await page.evaluate(() => document.querySelector('main [data-slot="card-header"] h2')?.textContent), 'Organization name not provided')
      verify('unnamed request retains current per-account cap', await page.evaluate(() => [...document.querySelectorAll('main dl > div')].map((field) => [field.querySelector('dt')?.textContent, field.querySelector('dd')?.textContent]).find(([label]) => label === 'Maximum agents per account')), ['Maximum agents per account', '3'])
      verify('legacy approve disabled', await page.evaluate(() => document.querySelector('button[type="submit"]')?.disabled))
      await visible(enabledButton(page, 'Reject request'))
      const before = state.calls.filter((call) => call.method === 'POST').length
      await page.evaluate(() => document.querySelector('main form').requestSubmit())
      await button(page, 'Reject request').focus(); await button(page, 'Reject request').press('Enter')
       await visible(page.locator('[role="status"]').filter({ hasText: exact('Request rejected.') }))
       await capture(page, state, 'rejected')
      verify('rejection has no credentials delivery section', await page.evaluate(() => ![...document.querySelectorAll('main h3')].some((el) => el.textContent === 'Initial credentials email')))
      verify('legacy implicit submit refused and rejection sent once', state.calls.filter((call) => call.method === 'POST').length, before + 1)
      verify('only legacy rejection transported', state.calls.filter((call) => call.method === 'POST').at(-1)?.payload.decision, 'reject')
    }
    await button(page, 'Back to requests').click(); await visible(review(1)); await review(1).click()
    state.decisionStatus = 409
    if (receipt.mode !== 'before') await page.locator('main input[type="checkbox"]').check()
    await enabledButton(page, 'Approve request').click(); await visible(errorToast('An organization with this name already exists.'))
    if (receipt.mode !== 'before') {
      verify('conflict preserves server cause', await page.evaluate(() => [...document.querySelectorAll('[data-sonner-toast][data-type="error"] [data-title]')].some((toast) => toast.textContent.includes('An organization with this name already exists.'))))
      verify('conflict never mislabels provisioning as race', await page.evaluate(() => !document.querySelector('main')?.textContent.includes('This request has already changed.')))
    }
    await capture(page, state, 'conflict')
    await button(page, 'Back to requests').click(); await visible(review(1))
    if (receipt.mode !== 'before') {
      verify('back restores queue heading focus', await page.evaluate(() => document.activeElement === document.querySelector('#payments-panel-admissions h2')))
      await button(page, 'Refresh requests').click(); await visible(review(1))
      state.decisionStatus = 200
      await review(1).click(); await page.locator('main input[type="checkbox"]').check()
      await enabledButton(page, 'Approve request').click()
      await visible(page.locator('[role="status"]').filter({ hasText: exact('Request approved.') })); await capture(page, state, 'approved')
      await button(page, 'Back to requests').click()
      await page.locator('main select').selectOption('approved'); await visible(review(3))
      for (const [number, status] of [[3, 'pending'], [4, 'sent'], [5, 'failed']]) {
        await review(number).click(); await visible(page.locator('main h3').filter({ hasText: exact('Initial credentials email') }))
        verify('delivery detail keeps approved status', await page.evaluate(() => document.querySelector('main [data-slot="badge"]')?.textContent), 'Approved')
        verify('delivery status belongs to original applicant', await page.evaluate((id) => document.querySelector('main')?.textContent.includes(`founder-${id}@example.test`), number))
        if (status !== 'failed') {
          verify('queued and SMTP accepted have no retry action', await page.evaluate(() => ![...document.querySelectorAll('main button')].some((el) => el.textContent === 'Retry credentials email')))
          await visible(page.locator('[role="status"]').filter({ hasText: status === 'pending' ? /queued for delivery/u : /does not guarantee inbox delivery/u }))
        } else {
          await visible(enabledButton(page, 'Retry credentials email'))
          await capture(page, state, 'email-failed')
          for (const failure of [503, 409]) {
            state.retryStatus = failure
            await enabledButton(page, 'Retry credentials email').click(); await visible(errorToast(failure === 409 ? 'The administrator has changed the password. Original credentials cannot be resent.' : 'Synthetic email retry unavailable.'))
            verify('retry error keeps approved decision', await page.evaluate(() => document.querySelector('main [data-slot="badge"]')?.textContent), 'Approved')
            if (failure === 409) verify('obsolete credentials refusal shows server text', await page.evaluate(() => [...document.querySelectorAll('[data-sonner-toast][data-type="error"] [data-title]')].find((toast) => toast.textContent === 'The administrator has changed the password. Original credentials cannot be resent.')?.textContent), 'The administrator has changed the password. Original credentials cannot be resent.')
            await capture(page, state, `email-retry-error-${failure}`)
          }
          state.retryStatus = 200
          const barrier = responseBarrier(state, (call) => call.path.endsWith('/retry-email'))
          await enabledButton(page, 'Retry credentials email').focus(); await button(page, 'Retry credentials email').press('Enter')
          await bounded(barrier.entered)
          await visible(page.locator('[role="status"]').filter({ hasText: exact('Queueing credentials email...') }))
          verify('pending retry locks Back', await page.evaluate(() => document.querySelector('main button[aria-label="Back to requests"]')?.disabled))
          verify('pending retry locks only its action without a decision form', await page.evaluate(() => !document.querySelector('main form') && [...document.querySelectorAll('main button')].find((el) => el.textContent === 'Retry credentials email')?.disabled))
          await capture(page, state, 'email-retry-pending'); barrier.release()
          await visible(page.locator('[role="status"]').filter({ hasText: /queued for delivery/u }))
           verify('successful retry preserves original request', await page.evaluate(() => document.querySelector('main [data-slot="card-header"] h2')?.textContent), 'Synthetic Delivery failed')
          verify('successful retry retains review note', await page.evaluate(() => document.querySelector('main')?.textContent.includes('Approved synthetic request')))
        }
        await capture(page, state, status === 'failed' ? 'email-requeued' : `email-${status}`)
        await button(page, 'Back to requests').click(); await visible(review(3))
      }
      await page.locator('main select').selectOption('pending')
      await visible(page.locator('[role="status"]').filter({ hasText: exact('No pending requests. New requests will appear here after submission.') }))
      state.listStatus = 503
      await button(page, 'Refresh requests').click()
      await visible(errorToast('Synthetic organization queue unavailable'))
      state.listStatus = 200
      await button(page, 'Retry').click()
      await visible(page.locator('[role="status"]').filter({ hasText: exact('No pending requests. New requests will appear here after submission.') }))
    }
  })
  if (receipt.mode !== 'before') for (const width of [390, 1440]) for (const theme of ['light', 'dark']) await scenario({ width, theme, queue: 'long' }, async (page, state) => {
    const review = (number) => page.locator(`button[aria-label="Review request from founder-${number}@example.test"]`)
    const shown = () => page.evaluate(() => [...document.querySelectorAll('main li button[aria-label]')].map((el) => Number(/founder-(\d+)@/u.exec(el.getAttribute('aria-label'))[1])))
    const pageNumber = (number) => visible(page.locator('[role="status"]').filter({ hasText: exact(`Page ${number}`) }))
    const listings = () => state.calls.filter((call) => call.path === listPath)
    const posts = () => state.calls.filter((call) => call.method === 'POST')
    const errorToast = (message) => page.locator('[data-sonner-toast][data-type="error"] [data-title]').filter({ hasText: exact(message) })
    const nav = (name) => button(page, name)

    await visible(review(1))
    verify('the head page holds the fifty newest requests', (await shown()).length, 50)
    verify('the head names neither a position nor an offset', listings().every((call) => call.params.cursor === undefined && call.params.offset === undefined))

    // Another reviewer decides the request the next position points at and one above it, and a request arrives above the queue.
    state.decideElsewhere(56, 57); state.arrive(0, 'Synthetic Late Arrival')
    await nav('Next').click(); await pageNumber(2); await visible(review(58))
    const resumed = listings().at(-1).params
    verify('next resumes strictly after a request that has left the queue', [state.positions.get(resumed.cursor)?.id, resumed.offset, await shown()], [uuid(57), undefined, [58, 59]])
    await capture(page, state, 'cursor-page-two')

    await nav('Previous').click(); await pageNumber(1); await visible(review(0))
    verify('previous reads the head again and finds the new arrival', (await shown()).slice(0, 3), [0, 1, 2])
    verify('previous goes back one page and no further', await page.evaluate(() => [...document.querySelectorAll('nav[aria-label="Organization admission pages"] button')].map((el) => el.disabled)), [true, true, false])

    await nav('Next').click(); await pageNumber(2); await visible(review(59))
    verify('the next page is the first unseen request', await shown(), [59])
    // The newest requests are read again on the way back: wait for that read, not for the cached page that shows meanwhile.
    const head = responseBarrier(state, (call) => call.path === listPath && call.params.status === 'pending' && call.params.cursor === undefined)
    await nav('Newest requests').click(); await bounded(head.entered); head.release()
    await pageNumber(1); await visible(review(0))
    verify('the way back to the newest requests drops every position', [listings().at(-1).params.cursor, listings().at(-1).params.offset, (await shown()).length], [undefined, undefined, 50])
    await nav('Next').click(); await pageNumber(2); await visible(review(59))
    await page.locator('main select').selectOption('approved'); await visible(review(3))
    verify('a filter change drops the history', [listings().at(-1).params.status, listings().at(-1).params.cursor], ['approved', undefined])
    await page.locator('main select').selectOption('pending'); await pageNumber(1); await visible(review(0))

    // The last request of the tail is decided elsewhere while its form is open.
    await nav('Next').click(); await pageNumber(2); await visible(review(59)); await review(59).click()
    await visible(button(page, 'Approve request'))
    state.decideElsewhere(59)
    await page.locator('main input[type="checkbox"]').check()
    await enabledButton(page, 'Approve request').click()
    await visible(errorToast('Organization admission request already has a different decision'))
    verify('the form acted on the request that was open and nothing else', posts().map((call) => call.path), [`${listPath}/${uuid(59)}/decision`])
    await page.waitForFunction(() => [...document.querySelectorAll('main form button')].every((el) => el.disabled), undefined, { timeout: 15_000 })
    verify('a conflict leaves no usable decision', await page.evaluate(() => [...document.querySelectorAll('main form button, main form textarea, main form input')].every((el) => el.disabled)))
    await button(page, 'Back to requests').click()
    await visible(page.locator('[role="status"]').filter({ hasText: exact('No pending requests. Return to the previous page.') }))
    verify('the empty tail offers no request to act on', await page.evaluate(() => document.querySelectorAll('main li').length), 0)
    verify('the empty tail can step back or return to the newest', await page.evaluate(() => [...document.querySelectorAll('nav[aria-label="Organization admission pages"] button')].map((el) => el.disabled)), [false, false, true])
    await capture(page, state, 'cursor-empty-tail')
    await nav('Previous').click(); await pageNumber(1); await visible(review(58))
    verify('stepping back lands on the head without the decided request', [(await shown()).includes(59), posts().length], [false, 1])
  })
})
