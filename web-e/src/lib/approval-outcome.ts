import type { ApprovalOutcome } from './agent-approvals-api.ts'
import type { TranslationKey } from './i18n/catalog.ts'

type OutcomeCopy = {
  readonly label: TranslationKey
  readonly detail: TranslationKey
  readonly variant: 'success' | 'destructive' | 'secondary' | 'outline'
}

const COPY = {
  succeeded: { label: 'Ran successfully', detail: 'The tool finished and reported success.', variant: 'success' },
  failed: { label: 'Run failed', detail: 'The tool started and reported an error.', variant: 'destructive' },
  not_dispatched: {
    label: 'Did not run', detail: 'The request failed before the tool started, so nothing ran.', variant: 'secondary',
  },
  unknown: {
    label: 'Outcome unknown',
    detail: 'The tool may have run. Check the destination before asking the agent to repeat this action.',
    variant: 'outline',
  },
} as const satisfies Record<ApprovalOutcome, OutcomeCopy>

/** What an approved request reports. An approval stored before outcomes were recorded has none and is never read as a success. */
export function approvalOutcomeCopy(outcome: ApprovalOutcome | null): (typeof COPY)[ApprovalOutcome] {
  return COPY[outcome ?? 'unknown']
}
