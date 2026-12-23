import { createContext, useContext } from 'react'

import type { FocusRequest, MoveReport, TicketPosition } from '@/hooks/use-board-moves'
import type { BoardMove } from '@/lib/board-ordering'
import type { BoardTicketCardOut, BoardTicketOut, TicketPatch } from '@/lib/board-tickets-api'
import type { VersionStore } from '@/lib/board-versions'
import type { BoardAccess, BoardColumnOut } from '@/lib/boards-api'

/** What every column and card of one board needs; the callbacks never change identity, so cards stay memoized. */
export type BoardView = {
  readonly tenant: string | null
  readonly boardId: string
  readonly boardName: string
  /** Heads every ticket's visible key, as in ROAD-12. */
  readonly boardKey: string
  readonly access: BoardAccess
  readonly userId: string | null
  readonly userName: string
  readonly columns: readonly BoardColumnOut[]
  readonly versions: VersionStore
  readonly openTicket: (ticketId: string) => void
  readonly moveTicket: (ticket: BoardTicketCardOut, move: BoardMove, report?: MoveReport) => void
  readonly positionOf: (ticket: BoardTicketCardOut) => TicketPosition
  readonly requestFocus: (request: FocusRequest) => void
}

/** Saves some fields of the open ticket against the version it was shown at; `onSuccess` hears the saved ticket. */
export type TicketSave = (patch: Omit<TicketPatch, 'expectedVersion'>, done?: { readonly onSuccess?: (saved: BoardTicketOut) => void }) => void

export const BoardViewContext = createContext<BoardView | null>(null)

export function useBoardView(): BoardView {
  const view = useContext(BoardViewContext)
  if (view === null) throw new Error('BoardViewContext is missing')
  return view
}

/** The card to hand keyboard focus to once its list shows it; the list that does so calls `done`. Kept apart from the view so a focus change re-renders lists, not cards. */
export type BoardFocus = { readonly request: FocusRequest | null; readonly done: () => void }

export const BoardFocusContext = createContext<BoardFocus>({ request: null, done: () => undefined })
