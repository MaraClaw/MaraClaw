import type { QueryKey } from '@tanstack/react-query'
import { useState } from 'react'

import { useInfiniteQuery } from '@/hooks/session-workspace'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { distinctById } from '@/lib/distinct-by-id'

/** Cursor pages of the choices one search lists. */
type ChoicesQuery<Choice> = {
  readonly queryKey: QueryKey
  readonly initialPageParam: string | null
  readonly queryFn: (context: { pageParam: string | null; signal: AbortSignal }) => Promise<ChoicesPage<Choice>>
  readonly getNextPageParam: (page: ChoicesPage<Choice>) => string | undefined
}
type ChoicesPage<Choice> = { readonly items: readonly Choice[]; readonly next_cursor: string | null }

/**
 * The options of a select whose list is searched and paged by the engine: pages of `queryFor` the typed search, and the
 * chosen one kept apart from them, so a search or page that no longer lists it neither drops nor hides it.
 */
export function useSearchChoices<Choice extends { readonly id: string }>(queryFor: (term: string) => ChoicesQuery<Choice>, enabled = true) {
  const [search, setSearch] = useState('')
  const term = useDebouncedValue(search).trim()
  const query = useInfiniteQuery({ ...queryFor(term), enabled })
  const [selected, setSelected] = useState<Choice | null>(null)
  const listed = distinctById(query.data?.pages)
  const options = selected === null || listed.some((choice) => choice.id === selected.id) ? listed : [selected, ...listed]
  return {
    query,
    search,
    setSearch,
    /** The settled search the options answer; empty when no search narrows them. */
    term,
    /** What the search lists, without the retained selection. */
    listed,
    /** `listed` plus the selection when the search does not list it. */
    options,
    selected,
    /** Nothing can be chosen: nothing is selected and nothing is listed (loading, failed or none match). */
    unavailable: selected === null && listed.length === 0,
    /** Remembers the choice with this id from the options, or none for the empty choice. */
    select(id: string) {
      setSelected(options.find((choice) => choice.id === id) ?? null)
    },
  }
}
