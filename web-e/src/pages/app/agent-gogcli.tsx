import { useTranslation } from '@/hooks/use-translation'
import { useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useState } from 'react'
import { toast } from 'sonner'

import { RequestErrorToast } from '@/components/request-error-toast'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { getGogcliStatus, setGogcliKeyring, startGogcliAuth } from '@/lib/gogcli-api'
import { userFacingRequestError } from '@/lib/http'
import { updateAgent, type AgentOut } from '@/lib/agents-api'

export function AgentGogcli({ agent }: { readonly agent: AgentOut }) {
  const { t: translate, owned } = useTranslation()
  const scope = useWorkspaceSession()
  const gogcli = useQuery({
    queryKey: ['gogcli', agent.id],
    queryFn: ({ signal }) => getGogcliStatus(agent.id, signal),
    enabled: Boolean(agent.gogcli_enabled),
    retry: false,
  })
  const [password, setPassword] = useState('')
  const [email, setEmail] = useState('')

  function fail(error: unknown, fallback: string) {
    if (!scope.isCurrent()) return
    toast.error(userFacingRequestError(error, owned(fallback)))
  }

  return (
    <section className="space-y-3 rounded-2xl border border-border p-4">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="font-display text-lg font-semibold">gogcli</h2>
          <p className="text-sm text-muted-foreground">{translate("Google CLI inside the agent container. Needs a running container.")}</p>
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={Boolean(agent.gogcli_enabled)}
            onChange={(event) =>
              scope.isCurrent() && void updateAgent(agent.id, { gogcli_enabled: event.target.checked }).then(() => {
                if (!scope.isCurrent()) return
                toast.success(event.target.checked ? translate('gogcli enabled') : translate('gogcli disabled'))
                void scope.client.invalidateQueries({ queryKey: ['agent', agent.id] })
              }).catch((error: unknown) => fail(error, 'Unable to update gogcli. Try again.'))
            }
          />
          {translate("Enabled")}</label>
      </div>
      {agent.gogcli_enabled ? (
        <>
          {gogcli.isError ? <RequestErrorToast error={gogcli.error} message="Unable to check Google sign-in status. Try again." /> : <p className="text-sm">
            {gogcli.data?.authenticated ? translate("Signed in as {account}", { account: gogcli.data.account_hint ?? translate("Account") }) : gogcli.data?.detail || translate("Not signed in")}
          </p>}
          <div className="grid gap-2 sm:grid-cols-2">
            <div>
              <Label htmlFor="kr">{translate("Keyring password")}</Label>
              <Input id="kr" type="password" value={password} onChange={scope.effect((event) => setPassword(event.target.value))} />
            </div>
            <div>
              <Label htmlFor="gemail">{translate("Google account")}</Label>
              <Input id="gemail" value={email} onChange={scope.effect((event) => setEmail(event.target.value))} />
            </div>
          </div>
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={!password}
              onClick={() =>
                scope.isCurrent() && void setGogcliKeyring(agent.id, password)
                  .then(scope.effect(() => toast.success(translate("Keyring saved"))))
                  .catch((error) => fail(error, 'Keyring failed'))
              }
            >
              {translate("Save keyring")}</Button>
            <Button
              size="sm"
              disabled={!email}
              onClick={() =>
                scope.isCurrent() && void startGogcliAuth(agent.id, email)
                  .then((result) => {
                    if (!scope.isCurrent()) return
                    toast.success(result.detail)
                    window.open(result.auth_url, '_blank', 'noopener')
                  })
                  .catch((error) => fail(error, 'Could not start OAuth'))
              }
            >
              {translate("Start Google OAuth")}</Button>
          </div>
        </>
      ) : null}
    </section>
  )
}
