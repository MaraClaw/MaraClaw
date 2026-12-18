import { Button } from '@/components/ui/button'
import { useTranslation } from '@/hooks/use-translation'
import type { DepartmentPages } from './users-department-queries'

export function DepartmentPager({ label, pages }: { readonly label: string; readonly pages: DepartmentPages }) {
  const { t, number } = useTranslation()
  if (!pages.paged) return null
  return (
    <nav aria-label={label} className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3">
      <p className="text-sm text-muted-foreground">{t('Page {page}', { page: number(pages.pageNumber) })}</p>
      <div className="flex gap-2">
        <Button type="button" variant="outline" size="sm" className="h-11 sm:h-9" disabled={pages.pageNumber === 1} onClick={pages.goPrevious}>{t('Previous')}</Button>
        <Button type="button" variant="outline" size="sm" className="h-11 sm:h-9" disabled={!pages.hasNext} onClick={pages.goNext}>{t('Next')}</Button>
      </div>
    </nav>
  )
}
