import { clawhubSearchOptions } from '@/hooks/agent-skills-options'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'
import { useQueryClient } from '@tanstack/react-query'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useState } from 'react'
import { useOutletContext } from 'react-router-dom'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { RequestErrorToast } from '@/components/request-error-toast'
import { userFacingRequestError } from '@/lib/http'
import { showRequestError } from '@/lib/request-error-toast'
import {
  browseSkillRead,
  browseSkills,
  importSkillFromUrl,
  importSkillToAgent,
  installClawhub,
  listSkills,
  type AgentOut,
} from '@/lib/workspace-api'

export function AgentSkillsPage() {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { agent } = useOutletContext<{ agent: AgentOut }>()
  const queryClient = useQueryClient()
  const [query, setQuery] = useState('')
  const [skillUrl, setSkillUrl] = useState('')
  const [browsePath, setBrowsePath] = useState('')
  const [browseContent, setBrowseContent] = useState('')
  const catalog = useQuery({ queryKey: ['skills'], queryFn: listSkills })
  const browse = useQuery({ queryKey: ['skill-browse', browsePath], queryFn: () => browseSkills(browsePath) })
  const settledQuery = useDebouncedValue(query)
  const clawhub = useQuery(clawhubSearchOptions(settledQuery))

  const importSkill = useMutation({
    onError(error) { showRequestError(userFacingRequestError(error, translate("Unable to install this skill. Try again.")), error) },
    mutationFn: (skillId: string) => importSkillToAgent(agent.id, skillId),
    onSuccess() {
      toast.success(translate("Skill copied into the agent workspace"))
      void queryClient.invalidateQueries({ queryKey: ['files', agent.id] })
    },
  })

  return (
    <div className="grid gap-6 p-6 lg:grid-cols-2">
      <section className="space-y-3">
        <h2 className="font-display text-lg font-semibold">{translate("Catalog")}</h2>
        {catalog.isError ? <RequestErrorToast error={catalog.error} message="Unable to load the skill catalog. Try again." /> : null}
        <ul className="space-y-2">
          {(catalog.data ?? []).map((skill) => (
            <li key={skill.id} className="flex items-center justify-between gap-2 rounded-xl border border-border px-3 py-2">
              <div>
                <p className="text-sm font-medium">{skill.name}</p>
                <p className="text-xs text-muted-foreground">{skill.description}</p>
              </div>
              <Button size="sm" variant="outline" onClick={() => importSkill.mutate(skill.id)}>
                {translate("Install")}</Button>
            </li>
          ))}
        </ul>
      </section>
      <section className="space-y-3">
        <h2 className="font-display text-lg font-semibold">ClawHub</h2>
        {clawhub.isError ? <RequestErrorToast error={clawhub.error} message={userFacingRequestError(clawhub.error, "Unable to search ClawHub. Try again.")} /> : null}
        <Input placeholder={translate("Search ClawHub")} value={query} onChange={scope.effect((event) => setQuery(event.target.value))} />
        <ul className="space-y-2">
          {(clawhub.data ?? []).map((row) => (
            <li key={row.slug} className="flex items-center justify-between gap-2 rounded-xl border border-border px-3 py-2">
              <div>
                <p className="text-sm font-medium">{row.name ?? row.slug}</p>
                <p className="text-xs text-muted-foreground">{row.description}</p>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() =>
                  scope.isCurrent() && void installClawhub(row.slug).then(scope.effect(() => toast.success(translate("Installed from ClawHub")))).catch(scope.effect((error: unknown) => showRequestError(userFacingRequestError(error, translate("Unable to install from ClawHub. Try again.")), error)))
                }
              >
                {translate("Add")}</Button>
            </li>
          ))}
        </ul>
        <form
          className="flex gap-2"
          onSubmit={(event) => {
            event.preventDefault()
            if (!scope.isCurrent()) return
            if (!skillUrl.trim()) return
            void importSkillFromUrl(skillUrl.trim()).then(() => {
              if (!scope.isCurrent()) return
              toast.success(translate("Imported from URL"))
              setSkillUrl('')
              void queryClient.invalidateQueries({ queryKey: ['skills'] })
            }).catch(scope.effect((error: unknown) => showRequestError(userFacingRequestError(error, translate("Unable to import this skill. Try again.")), error)))
          }}
        >
        <Input placeholder="https://…/skill.md" value={skillUrl} onChange={scope.effect((event) => setSkillUrl(event.target.value))} />
          <Button type="submit" size="sm" variant="outline">
            {translate("Import URL")}</Button>
        </form>
      </section>
      <section className="space-y-3 lg:col-span-2">
        <h2 className="font-display text-lg font-semibold">{translate("Browse skill files")}</h2>
        {browse.isError ? <RequestErrorToast error={browse.error} message="Unable to load skill files. Try again." /> : null}
        <div className="flex gap-2 text-xs">
        <button type="button" className="text-primary" onClick={scope.effect(() => setBrowsePath(''))}>
            {translate("Root")}</button>
          {browsePath ? <span className="text-muted-foreground">{browsePath}</span> : null}
        </div>
        <ul className="grid gap-2 sm:grid-cols-2">
          {(browse.data ?? []).map((entry) => (
            <li key={entry.path}>
              <button
                type="button"
                className="w-full truncate rounded-xl border border-border px-3 py-2 text-left text-sm hover:bg-muted"
                onClick={() => {
                  if (!scope.isCurrent()) return
                  if (entry.is_dir) {
                    setBrowsePath(entry.path)
                    setBrowseContent('')
                    return
                  }
                  void browseSkillRead(entry.path).then(scope.effect((row) => setBrowseContent(row.content))).catch(scope.effect((error: unknown) => showRequestError(userFacingRequestError(error, translate("Unable to read this skill file. Try again.")), error)))
                }}
              >
                {entry.is_dir ? '▸ ' : ''}
                {entry.name}
              </button>
            </li>
          ))}
        </ul>
        {browseContent ? (
          <pre className="max-h-80 overflow-auto rounded-xl border border-border bg-muted/40 p-3 text-xs">{browseContent}</pre>
        ) : null}
      </section>
    </div>
  )
}
