import { InstalledSkillInventorySchema } from './engine-contracts.generated.ts'
import { apiRequest } from './http.ts'

export type InstalledAgentSkill = {
  readonly name: string
  readonly path: string
}

/**
 * The agent's installed skills from one engine inventory of its `skills/` folder (a missing folder is an empty list,
 * every error stays an error), in the mention picker's locale order. The request belongs to the session owner current
 * when it starts and follows `signal`.
 */
export async function listInstalledAgentSkills(agentId: string, signal?: AbortSignal): Promise<readonly InstalledAgentSkill[]> {
  const { items } = await apiRequest(`/api/agents/${encodeURIComponent(agentId)}/files/installed-skills`, {
    schema: InstalledSkillInventorySchema,
    ...(signal === undefined ? {} : { signal }),
  })
  return items.map(({ name, path }) => ({ name, path })).sort((left, right) => left.name.localeCompare(right.name))
}