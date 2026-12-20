import * as TooltipPrimitive from '@radix-ui/react-tooltip'
import type { ReactNode } from 'react'

/**
 * Hover and focus label for an icon-only control. The wrapping span keeps the tooltip reachable when the control is
 * disabled (disabled buttons drop pointer events); the control itself still needs an `aria-label` with the same text.
 */
export function IconTooltip({ label, children }: { readonly label: ReactNode; readonly children: ReactNode }) {
  return (
    <TooltipPrimitive.Provider delayDuration={300}>
      <TooltipPrimitive.Root>
        <TooltipPrimitive.Trigger asChild>
          <span data-slot="icon-tooltip" className="inline-flex">{children}</span>
        </TooltipPrimitive.Trigger>
        <TooltipPrimitive.Portal>
          <TooltipPrimitive.Content sideOffset={6} className="z-50 max-w-[calc(100vw-2rem)] rounded-lg border border-border bg-popover px-3 py-2 text-sm text-popover-foreground shadow-md">
            {label}
          </TooltipPrimitive.Content>
        </TooltipPrimitive.Portal>
      </TooltipPrimitive.Root>
    </TooltipPrimitive.Provider>
  )
}
