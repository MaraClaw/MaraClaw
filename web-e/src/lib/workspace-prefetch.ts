import { noop, type QueryExecuteOptions, type QueryFunction, type QueryKey } from '@tanstack/react-query'

import type { SessionQueryScope } from '../hooks/session-query-scope.ts'
import { admissionAccessOptions } from './admission-access.ts'
import { agentExistenceOptions, agentOptions } from './agents-query.ts'
import { myTenantOptions } from './auth-api.ts'
import { onboardingStatusOptions } from './onboarding-api.ts'

/**
 * A cold link into agent chat: start the agent layout and chat chunks and the gates' reads (organization, admission
 * access, onboarding, the agent) together instead of one gate at a time. Each read uses its gate's options on the
 * owner's client, so the gates find those cache entries and still make every redirect decision; failures are theirs.
 * Left out: the OpenClaw update check (its gate opens only on a fetch after mount), the session POST, history and
 * the socket ticket, which start only once the gates have passed.
 */
export function prefetchAgentChat(scope: SessionQueryScope, link: {
  readonly agentId: string
  readonly tenantId: string | null
  readonly preloadRoutes: () => void
}) {
  link.preloadRoutes()
  prefetch(scope, myTenantOptions())
  prefetch(scope, admissionAccessOptions(scope.owner, link.tenantId))
  prefetch(scope, onboardingStatusOptions())
  prefetch(scope, agentExistenceOptions())
  prefetch(scope, agentOptions(link.agentId, true))
}

function prefetch<Data, Key extends QueryKey>(
  scope: SessionQueryScope,
  options: Omit<QueryExecuteOptions<Data, Error, Data, Data, Key>, 'queryFn'> & { readonly queryFn: QueryFunction<Data, Key> },
) {
  // Fenced like the scoped useQuery, so a retired owner's read neither starts nor lands.
  void scope.client.query({ ...options, queryFn: (context) => scope.run(() => options.queryFn(context)) }).catch(noop)
}
