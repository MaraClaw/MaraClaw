import { useId, useRef, useState, type FormEvent } from 'react'

import { capacityActionClass } from '@/components/capacity/capacity-labels'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { useTranslation } from '@/hooks/use-translation'
import { CAPACITY_EVIDENCE_ACCEPT, evidenceFileProblem } from '@/lib/capacity-forms'

export type ReceiptDraft = { readonly file: File; readonly attemptId: string }

export function RenewalUploadForm({ draft, pending, ready, onSelect, onUpload }: {
  readonly draft: ReceiptDraft | null
  readonly pending: boolean
  readonly ready: boolean
  readonly onSelect: (draft: ReceiptDraft | null) => void
  readonly onUpload: (draft: ReceiptDraft) => void
}) {
  const { t, owned } = useTranslation()
  const field = useId()
  const input = useRef<HTMLInputElement>(null)
  const [error, setError] = useState<string | null>(null)

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!ready || pending) return
    if (!draft || error !== null) {
      setError(error ?? 'Choose a receipt to upload.')
      input.current?.focus()
      return
    }
    onUpload(draft)
  }

  return <Card>
    <CardHeader><h2 className="font-display text-lg font-semibold">{t('Upload transfer receipt')}</h2></CardHeader>
    <CardContent>
      <form method="post" noValidate className="flex flex-col gap-4" onSubmit={submit}>
        <div className="flex flex-col items-start gap-2">
          <input ref={input} id={field} name="file" type="file" accept={CAPACITY_EVIDENCE_ACCEPT} disabled={pending}
            className="peer sr-only"
            aria-label={t('Transfer receipt')} aria-required="true" aria-invalid={error !== null}
            aria-describedby={error === null ? field + '-hint' : field + '-hint ' + field + '-error'}
            onChange={(event) => {
              const file = event.currentTarget.files?.[0]
              if (!file) return
              event.currentTarget.value = ''
              const problem = evidenceFileProblem(file)
              setError(problem)
              onSelect(problem === null ? { file, attemptId: crypto.randomUUID() } : null)
            }} />
          <Button asChild variant="outline" className="min-h-11 max-w-full peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-focus-visible:ring-offset-2">
            <label htmlFor={field} className={pending ? 'cursor-not-allowed opacity-50' : 'cursor-pointer'}>{t('Choose receipt')}</label>
          </Button>
          <p role="status" className="max-w-full text-sm">{draft?.file.name ?? t('No receipt selected')}</p>
          <p id={field + '-hint'} className="text-sm text-muted-foreground">{t('PNG, JPEG, WebP or PDF, up to 10 MiB. If the upload fails, retry without changing the file.')}</p>
          {error !== null ? <p id={field + '-error'} role="alert" className="text-sm text-destructive">{owned(error)}</p> : null}
        </div>
        <Button type="submit" className={'self-start ' + capacityActionClass} disabled={pending || !ready}>{t('Send receipt for review')}</Button>
        <p role="status" className="text-sm text-muted-foreground">{pending ? t('Uploading receipt…') : ''}</p>
      </form>
    </CardContent>
  </Card>
}
