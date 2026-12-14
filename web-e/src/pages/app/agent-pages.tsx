import { useTranslation } from '@/hooks/use-translation'
import { useQueryClient } from '@tanstack/react-query'
import { useInfiniteQuery, useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useState } from 'react'
import { useOutletContext } from 'react-router-dom'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { agentFilesQuery, loadedFiles } from '@/lib/agent-files-query'
import { userFacingRequestError } from '@/lib/http'
import { showRequestError } from '@/lib/request-error-toast'
import { RequestErrorToast } from '@/components/request-error-toast'
import { publishWorkspacePage, unpublishPage } from '@/lib/pages-api'
import { loadedPublishedPages, PAGES_CHOOSER_START_FOLDER, publishedPagesQuery } from '@/lib/published-pages-query'
import type { AgentOut } from '@/lib/workspace-api'

export function AgentPagesPage() {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { agent } = useOutletContext<{ agent: AgentOut }>()
  const queryClient = useQueryClient()
  const canManage = agent.access_level === 'manage'
  const [path, setPath] = useState(PAGES_CHOOSER_START_FOLDER)
  const shelf = useInfiniteQuery(publishedPagesQuery(scope, agent.id))
  const pages = loadedPublishedPages(shelf.data?.pages)
  const listing = useInfiniteQuery(agentFilesQuery(scope, agent.id, path))
  const files = loadedFiles(listing.data?.pages)

  const publish = useMutation({
    mutationFn: (filePath: string) => publishWorkspacePage(agent.id, filePath),
    onSuccess(page) {
      toast.success(translate("Published {title}", { title: page.title ?? page.source_path }))
      void queryClient.invalidateQueries({ queryKey: ['pages', agent.id] })
    },
    onError(error) {
      toast.error(userFacingRequestError(error, translate("Publish failed")))
    },
  })

  return (
    <div className="grid min-h-[28rem] grid-cols-1 md:grid-cols-[240px_1fr]">
      <aside className="space-y-2 border-b border-border p-3 md:border-r md:border-b-0">
        <p id="pages-chooser-heading" className="text-xs text-muted-foreground">{translate("HTML files in the workspace")}</p>
        <button type="button" className="text-xs text-primary" onClick={scope.effect(() => setPath(''))}>
          {translate("Root")}</button>
        {listing.isPaused || listing.isPending || listing.isFetchingNextPage || (!listing.isError && files.length === 0) ? <p role="status" className="text-xs text-muted-foreground">
          {listing.isPaused ? translate("You are offline. Files will load when you reconnect.")
            : listing.isPending ? translate("Loading files...")
            : listing.isFetchingNextPage ? translate("Loading more files...")
            : translate("This folder is empty.")}
        </p> : null}
        <ul aria-labelledby="pages-chooser-heading" className="space-y-1">
          {files.map((file) => (
            <li key={`${file.is_dir}:${file.path}`}>
              <button
                type="button"
                className="w-full truncate rounded-lg px-2 py-1 text-left text-sm hover:bg-muted"
                onClick={() => {
                  if (!scope.isCurrent()) return
                  if (file.is_dir) {
                    setPath(file.path)
                    return
                  }
                  if (!canManage) return
                  if (!file.name.toLowerCase().endsWith('.html') && !file.name.toLowerCase().endsWith('.htm')) {
                    toast.error(translate("Only .html files can be published"))
                    return
                  }
                  publish.mutate(file.path)
                }}
              >
                {file.is_dir ? `${file.name}/` : file.name}
              </button>
            </li>
          ))}
        </ul>
        {listing.isError ? <RequestErrorToast error={listing.error} message={listing.isFetchNextPageError ? 'Could not load more files. Your loaded files are still available.' : 'Unable to load workspace files. Try again.'} /> : null}
        {listing.hasNextPage || listing.isError ? (
          <Button type="button" size="sm" variant="outline" className="min-h-11 w-full"
            disabled={listing.isFetching || listing.isPaused}
            onClick={() => {
              if (listing.isFetching || !scope.isCurrent()) return
              if (listing.isFetchNextPageError || !listing.isError) void listing.fetchNextPage()
              else void listing.refetch()
            }}>
            {listing.isError ? translate("Retry loading files") : translate("Load more files")}
          </Button>
        ) : null}
      </aside>
      <div className="space-y-3 p-4">
        <div>
          <h2 id="published-pages-heading" className="font-display text-lg font-semibold">{translate("Published pages")}</h2>
          {shelf.isError ? <RequestErrorToast error={shelf.error} message={shelf.isFetchNextPageError ? 'Could not load more published pages. Your loaded pages are still available.' : 'Unable to load published pages. Try again.'} /> : null}
          <p className="text-sm text-muted-foreground">{translate("Anyone with the link can open `/p/")}{'{id}'}{translate("` without signing in.")}</p>
        </div>
        {shelf.isPaused || shelf.isPending || shelf.isFetchingNextPage || (!shelf.isError && pages.length === 0) ? <p role="status" className="text-sm text-muted-foreground">
          {shelf.isPaused ? translate("You are offline. Published pages will load when you reconnect.")
            : shelf.isPending ? translate("Loading published pages...")
            : shelf.isFetchingNextPage ? translate("Loading more published pages...")
            : translate("No pages published yet.")}
        </p> : null}
        <ul aria-labelledby="published-pages-heading" className="space-y-2">
          {pages.map((page) => (
            <li key={page.id} className="rounded-xl border border-border px-3 py-2">
              <p className="text-sm font-medium">{page.title || page.source_path}</p>
              <p className="text-xs text-muted-foreground">
                {page.source_path} · {page.view_count} {translate("views")}</p>
              <div className="mt-2 flex flex-wrap gap-2">
                <Button size="sm" variant="outline" asChild>
                  <a href={page.url} target="_blank" rel="noreferrer">
                    {translate("Open")}</a>
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => scope.isCurrent() && void navigator.clipboard.writeText(`${window.location.origin}${page.url}`).then(scope.effect(() => toast.success(translate("Copied")))).catch(scope.rethrowCurrent)}
                >
                  {translate("Copy link")}</Button>
                {canManage ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() =>
                      scope.isCurrent() && void unpublishPage(page.id).then(() => {
                        if (!scope.isCurrent()) return
                        toast.success(translate("Unpublished"))
                        void queryClient.invalidateQueries({ queryKey: ['pages', agent.id] })
                      }).catch(scope.effect((error: unknown) => showRequestError(userFacingRequestError(error, translate("Unable to unpublish this page. Try again.")), error)))
                    }
                  >
                    {translate("Unpublish")}</Button>
                ) : null}
              </div>
            </li>
          ))}
        </ul>
        {shelf.hasNextPage || shelf.isError ? (
          <Button type="button" size="sm" variant="outline" className="min-h-11"
            disabled={shelf.isFetching || shelf.isPaused}
            onClick={() => {
              if (shelf.isFetching || !scope.isCurrent()) return
              if (shelf.isFetchNextPageError || !shelf.isError) void shelf.fetchNextPage()
              else void shelf.refetch()
            }}>
            {shelf.isError ? translate("Retry loading published pages") : translate("Load more published pages")}
          </Button>
        ) : null}
        {canManage ? (
          <PublishPath onPublish={(value) => publish.mutate(value)} />
        ) : (
          <p className="text-sm text-muted-foreground">{translate("You can view published links. Publishing needs manage access.")}</p>
        )}
      </div>
    </div>
  )
}

function PublishPath({ onPublish }: { onPublish: (path: string) => void }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const [value, setValue] = useState('')
  return (
    <div className="flex gap-2">
      <Input
        value={value}
        onChange={scope.effect((event) => setValue(event.target.value))}
        placeholder="workspace/site/index.html"
      />
      <Button size="sm" disabled={!value.trim()} onClick={scope.effect(() => onPublish(value.trim()))}>
        {translate("Publish path")}</Button>
    </div>
  )
}
