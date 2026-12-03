import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

import App from './App.tsx'
import { ThemeProvider } from './hooks/theme-provider.tsx'
import { TranslationProvider } from './hooks/translation-provider.tsx'
import { isSpeculativeImportFailure } from './lib/retrying-import.ts'
import './index.css'

const CHUNK_RELOAD_KEY = 'maraclaw-chunk-reload'

// A deploy replaced the hashed chunks this tab was built against; reload once per URL to fetch the new build.
// Vite fires this before the failed import reaches its callers, so decide a task later: a route preload that failed
// with no page waiting for it is not a stale deploy, and the route imports again when it renders.
window.addEventListener('vite:preloadError', (event) => {
  const href = window.location.href
  if (sessionStorage.getItem(CHUNK_RELOAD_KEY) === href) return
  setTimeout(() => {
    if (isSpeculativeImportFailure(event.payload) || sessionStorage.getItem(CHUNK_RELOAD_KEY) === href) return
    sessionStorage.setItem(CHUNK_RELOAD_KEY, href)
    window.location.reload()
  })
})

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ThemeProvider>
      <TranslationProvider>
        <App />
      </TranslationProvider>
    </ThemeProvider>
  </StrictMode>,
)
