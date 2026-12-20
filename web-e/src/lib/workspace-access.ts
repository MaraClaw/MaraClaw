import { isAdmissionAccessPath } from './admission-access.ts'

export const BOARDS_PATH = '/app/boards'
const organizationPaths: readonly string[] = ['/app/okr', '/app/directory']

/** What the tenant read says about the organization. `boards_enabled` is loose in the generated schema, so only `true` counts. */
export type WorkspaceTenant = { readonly is_default_end_user_org: boolean; readonly boards_enabled?: unknown }

function under(pathname: string, path: string): boolean {
  const lower = pathname.toLowerCase()
  return lower === path || lower.startsWith(`${path}/`)
}

/** Paths whose availability the tenant decides: the organization features and Boards. */
export function isTenantGatedPath(pathname: string): boolean {
  return under(pathname, BOARDS_PATH) || organizationPaths.some((path) => under(pathname, path))
}

/**
 * Whether the tenant opens `pathname`. `tenant` is undefined until its read has succeeded, so while it loads or has
 * failed no gated path is open and no gated entry shows (the rail never flashes Boards). Other paths always open.
 */
export function tenantAllowsPath(pathname: string, tenant: WorkspaceTenant | undefined): boolean {
  if (under(pathname, BOARDS_PATH)) return tenant !== undefined && !tenant.is_default_end_user_org && tenant.boards_enabled === true
  if (organizationPaths.some((path) => under(pathname, path))) return tenant !== undefined && !tenant.is_default_end_user_org
  return true
}

/** The workspace rail entries this member may see: admission applicants keep only their paths, and the tenant gates the rest. */
export function visibleWorkspaceNav<Item extends { readonly to: string }>(
  items: readonly Item[],
  access: { readonly workspaceAllowed: boolean; readonly tenant: WorkspaceTenant | undefined },
): Item[] {
  return items.filter((item) =>
    (access.workspaceAllowed || isAdmissionAccessPath(item.to)) && tenantAllowsPath(item.to, access.tenant))
}
