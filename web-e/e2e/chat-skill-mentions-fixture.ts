import { expect, type Page } from '@playwright/test'
import type { FileInfo } from '../src/lib/workspace-api'
import { prepareChat } from './chat-identity-fixture'
import { originalAgent, originalToken, replacementAgent } from './session-fencing-fixture'

const file = (path: string, is_dir = false): FileInfo => ({ name: path.split('/').at(-1) ?? '', path, is_dir, size: 0 })
export const inventoryPath = `/api/agents/${originalAgent.id}/files/installed-skills`

export async function prepareChatSkills(page: Page) {
  const chat = await prepareChat(page)
  const files = new Map<string, readonly FileInfo[]>([
    ['', [file('skills', true)]],
    ['skills', [file('skills/audit-review', true), file('skills/quick-start', true), file('skills/report.md'),
      file('skills/.private', true), file('skills/.hidden.md'), file('skills/no-entry', true)]],
    ['skills/audit-review', [file('skills/audit-review/SKILL.md')]],
    ['skills/quick-start', [file('skills/quick-start/skill.md')]],
    ['skills/no-entry', [file('skills/no-entry/README.md')]],
  ])
  // What the engine's inventory reports for the folders above (its rules are engine tests); Files changes keep it in step.
  const installed = new Map([
    ['audit-review', 'skills/audit-review/SKILL.md'], ['quick-start', 'skills/quick-start/skill.md'], ['report', 'skills/report.md'],
  ])
  const requests: string[] = []
  const install = (name: string) => {
    files.set('skills', [...files.get('skills') ?? [], file(`skills/${name}`, true)])
    files.set(`skills/${name}`, [file(`skills/${name}/SKILL.md`)])
    installed.set(name, `skills/${name}/SKILL.md`)
  }
  let status = 200
  let delayed: { readonly requested: ReturnType<typeof Promise.withResolvers<void>>; readonly released: ReturnType<typeof Promise.withResolvers<void>> } | undefined
  await page.route('**/api/agents/*/files/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    if (url.pathname === `/api/agents/${originalAgent.id}/files/import-skill`) {
      expect(request.method()).toBe('POST')
      expect(request.postDataJSON()).toEqual({ skill_id: 'cache-addition' })
      install('cache-addition')
      return route.fulfill({ json: { status: 'ok' } })
    }
    if (url.pathname.endsWith('/files/installed-skills')) {
      expect(request.method()).toBe('GET')
      expect(url.search).toBe('')
      requests.push(url.pathname)
      if (url.pathname === `/api/agents/${replacementAgent.id}/files/installed-skills`) {
        return route.fulfill({ json: { items: [{ name: 'replacement-only', path: 'skills/replacement-only.md' }] } })
      }
      expect(url.pathname).toBe(inventoryPath)
      const gate = delayed
      if (gate) {
        delayed = undefined
        gate.requested.resolve()
        await gate.released.promise
      }
      if (status !== 200) return route.fulfill({ status, json: { detail: 'Installed files unavailable' } })
      const items = [...installed].map(([name, path]) => ({ name, path })).sort((left, right) => left.name < right.name ? -1 : 1)
      return route.fulfill({ json: { items } })
    }
    const path = url.searchParams.get('path') ?? ''
    if (url.pathname === `/api/agents/${originalAgent.id}/files/page`) {
      expect(request.method()).toBe('GET')
      expect([...url.searchParams.keys()]).toEqual(['path', 'limit'])
      expect(url.searchParams.get('limit')).toBe('100')
      expect(files.has(path), `Unexpected paged Files path: ${path}`).toBe(true)
      requests.push(`${url.pathname}:${path}`)
      return route.fulfill({ json: { items: files.get(path), next_cursor: null } })
    }
    expect([...url.searchParams.keys()]).toEqual(path ? ['path'] : [])
    requests.push(`${url.pathname}:${path}`)
    if (url.pathname === `/api/agents/${originalAgent.id}/files/content`) {
      expect(path).toBe('skills/report.md')
      if (request.method() === 'DELETE') {
        files.set('skills', (files.get('skills') ?? []).filter((entry) => entry.path !== path))
        for (const [name, entry] of installed) if (entry === path) installed.delete(name)
        return route.fulfill({ status: 204 })
      }
      expect(request.method()).toBe('GET')
      return route.fulfill({ json: { path, content: '# Report skill', version_token: 'report-v1', size: 14, binary: false } })
    }
    expect(request.method()).toBe('GET')
    expect(url.pathname, `Unexpected Files request: ${url.pathname}`).toBe(`/api/agents/${originalAgent.id}/files/revisions`)
    expect(path).toBe('skills/report.md')
    return route.fulfill({ json: [] })
  })
  await page.route('**/api/skills/**', async (route) => {
    const request = route.request()
    expect(request.method()).toBe('GET')
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    const url = new URL(request.url())
    expect(url.search).toBe('')
    switch (url.pathname) {
      case '/api/skills/': return route.fulfill({ json: [{ id: 'cache-addition', name: 'Cache addition' }] })
      case '/api/skills/browse/list': return route.fulfill({ json: [] })
      default: throw new Error(`Unexpected skill catalog endpoint: ${url.pathname}`)
    }
  })
  return {
    chat, requests,
    /** The inventory requests for the original agent, and every Files listing (paged or not) of a folder under skills/. */
    inventoryRequests: () => requests.filter((request) => request === inventoryPath),
    folderListings: () => requests.filter((request) => /\/files\/(?:page)?:skills\//.test(request)),
    clear: () => { files.set('skills', []); installed.clear() },
    setStatus: (next: number) => { status = next },
    install,
    holdNextList: () => {
      const gate = { requested: Promise.withResolvers<void>(), released: Promise.withResolvers<void>() }
      delayed = gate
      return { requested: gate.requested.promise, release: () => gate.released.resolve() }
    },
  }
}
