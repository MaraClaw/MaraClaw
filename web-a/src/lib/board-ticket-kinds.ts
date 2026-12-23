import type { BoardTicketPriority, BoardTicketType } from './engine-contracts.generated.ts'

export { BoardTicketPriorityValues, BoardTicketTypeValues } from './engine-contracts.generated.ts'
export type { BoardTicketPriority, BoardTicketType } from './engine-contracts.generated.ts'

/** What the engine gives a ticket whose create names neither. */
export const DEFAULT_TICKET_TYPE: BoardTicketType = 'task'
export const DEFAULT_TICKET_PRIORITY: BoardTicketPriority = 'medium'

/** The name of each type and priority, as a translation key. */
export const TICKET_TYPE_LABELS = { task: 'Task', bug: 'Bug', story: 'Story' } as const satisfies Record<BoardTicketType, string>
export const TICKET_PRIORITY_LABELS = {
  highest: 'Highest', high: 'High', medium: 'Medium', low: 'Low', lowest: 'Lowest',
} as const satisfies Record<BoardTicketPriority, string>
