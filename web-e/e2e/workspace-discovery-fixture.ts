import { expect, type Page, type Request } from '@playwright/test'
import { prepareChat } from './chat-identity-fixture'
import { tool } from './agent-tools-fixture'
import { originalAgent, originalToken, replacementAgent, replacementToken } from './session-fencing-fixture'

export const agentPath = (tab: string, agentId = originalAgent.id) => `/app/agents/${agentId}/${tab}`
export const discoveryKey = (kind: string, path = '', agentId = originalAgent.id) => `${kind}:${agentId}:${path}`
const file = (path: string, is_dir = false) => ({ name: path.split('/').at(-1), path, is_dir, size: 0 })
export const folderNames = Array.from({ length: 17 }, (_, index) => `folder-${String(index).padStart(2, '0')}`)

export async function prepareDiscovery(page: Page) {
  const chat = await prepareChat(page)
  const requests: { readonly key: string; readonly request: Request }[] = []
  const waiting = new Map<string, ReturnType<typeof createHold>>()
  const holds: ReturnType<typeof createHold>[] = []
  function createHold() {
    return { requested: Promise.withResolvers<Request>(), release: Promise.withResolvers<void>(), finished: Promise.withResolvers<void>() }
  }
  await page.route(/\/api\/(?:agents\/[^/]+\/files\/|pages\/page|tools\/agents\/[^/]+\/with-config)/, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const token = request.headers()['authorization']
    expect([`Bearer ${originalToken}`, `Bearer ${replacementToken}`]).toContain(token)
    expect(request.method()).toBe('GET')
    const current = token === `Bearer ${replacementToken}`
    const agentId = url.pathname.match(/\/agents\/([^/]+)/)?.[1] ?? url.searchParams.get('agent_id')
    expect([originalAgent.id, replacementAgent.id]).toContain(agentId)
    const path = url.searchParams.get('path') ?? ''
    const kind = url.pathname.endsWith('/files/installed-skills') ? 'skills'
      : url.pathname.includes('/files/') ? 'files' : url.pathname.includes('/tools/') ? 'tools' : 'pages'
    const key = discoveryKey(kind, path, agentId ?? '')
    requests.push({ key, request })
    const hold = waiting.get(key)
    if (hold) {
      waiting.delete(key)
      hold.requested.resolve(request)
      await hold.release.promise
    }
    try {
      const owner = current ? 'current-owner' : 'old-owner'
      if (kind === 'pages') return await route.fulfill({ json: { items: [{ id: `${owner}-page`, short_id: owner, source_path: 'workspace/site.html', title: `${owner} page`, view_count: 3, created_at: '2030-01-01T00:00:00Z', url: `/p/${owner}` }], next_cursor: null } })
      if (kind === 'tools') return await route.fulfill({ json: [{ ...tool, display_name: `${owner} tool` }] })
      if (kind === 'skills') {
        expect(url.search).toBe('')
        const items = current ? [{ name: 'current-only', path: 'skills/current-only.md' }]
          : [...folderNames.map((name) => ({ name, path: `skills/${name}/SKILL.md` })), { name: 'flat', path: 'skills/flat.md' }]
        return await route.fulfill({ json: { items } })
      }
      const listings: Record<string, ReturnType<typeof file>[]> = {
        workspace: [file('workspace/held', true), file('workspace/site.html')],
        'workspace/held': [file('workspace/late.html')],
        '': [file('workspace/fresh.html')],
      }
      expect(Object.hasOwn(listings, path)).toBe(true)
      return await route.fulfill({ json: { items: listings[path], next_cursor: null } })
    } finally { hold?.finished.resolve() }
  })
  return {
    chat, requests,
    hold(key: string) {
      const hold = createHold()
      waiting.set(key, hold)
      holds.push(hold)
      return { requested: hold.requested.promise, release: async () => { hold.release.resolve(); await hold.finished.promise } }
    },
    releaseAll() { for (const hold of holds) hold.release.resolve() },
  }
}
