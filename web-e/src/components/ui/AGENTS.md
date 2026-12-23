# ui/ - shadcn-style primitives

**Generated:** 2026-11-01 · Parent: `web-e/AGENTS.md`

## OVERVIEW

Hand-maintained shadcn **new-york** primitives (Radix + CVA + `cn`). Shared by landing, auth, and `/app` — not a full shadcn dump.

## STRUCTURE

| File | Exports | Used for |
|------|---------|----------|
| `button.tsx`, `button-variants.ts` | `Button`, `buttonVariants` (separate modules) | Landing, auth, `/app` |
| `avatar.tsx` | `Avatar`, `AvatarKind` | A person's (circle) or agent's (rounded square) picture at 28, 40 or 80 px beside their name, or initials when there is none or it does not load. Decorative (`aria-hidden`): always write the name beside it. Requests only root-relative addresses (`lib/avatar-path.ts`); the frame is `bg-muted`: on a muted surface pass a `className` background. The same file as in `web-a` |
| `badge.tsx`, `badge-variants.ts` | `Badge`, `badgeVariants` (separate modules) | Landing, auth chrome, status labels in directory, admissions and agent tabs |
| `card.tsx` | `Card`, `CardHeader`, `CardTitle`, `CardDescription`, `CardContent`, `CardFooter` | Landing sections, settings, agents list, directory, update cards |
| `accordion.tsx` | `Accordion`, `AccordionItem`, `AccordionTrigger`, `AccordionContent` | Faq |
| `separator.tsx` | `Separator` | SiteFooter |
| `sheet.tsx` | `Sheet`, `SheetTrigger`, `SheetClose`, `SheetContent`, `SheetHeader`, `SheetTitle`, `SheetDescription` | Mobile nav (Dialog-based); Board settings (its Close button is a 44px target); the board ticket sheet (`onEscapeKeyDown` and `onCloseAutoFocus` keep an open form and return focus to the card) |
| `tooltip.tsx` | `Tooltip`, `TooltipTrigger`, `TooltipContent`, `TooltipProvider`, `IconTooltip` | Agent Settings icon actions (`IconTooltip` wraps the control in a span so disabled buttons still show it; the button keeps its own `aria-label`) |
| `input.tsx` | `Input` | Auth + workspace forms |
| `label.tsx` | `Label` | Auth + workspace forms |
| `textarea.tsx` | `Textarea` | Chat composer, clawbook, OKR, files, agent settings and forms |
| `password-field.tsx` | `PasswordField` | register, reset-password, settings |
| `select.tsx`, `select-options.ts` | `Select` | Native form select with styled Radix options; same radius as Input, custom chevron, `fit` hugs content; blurs after a pointer pick |

Config truth: `/components.json` (style new-york, baseColor zinc, cssVariables, aliases, Lucide).

## WHERE TO LOOK

| Task | Location |
|------|----------|
| Add a primitive | New file here; match patterns below; wire via `@/components/ui/…` |
| Variants / sizes | CVA on Button/Badge; extend variants carefully |
| Class merge | Always `@/lib/utils` → `cn()` |
| Tokens | Semantic Tailwind from `src/index.css` - not hard hex in primitives |

## CONVENTIONS

- Named exports only; `data-slot="…"` on roots.
- `Select` keeps a native `<select>` as its trigger, ref, event and form owner: `rounded-xl` like Input/Button, custom chevron, `fit` hugs content. `select-options.ts` reads native labels/options for the named Radix listbox; a list item is keyed by its place and label, because Radix keeps the text an item was mounted with for typing on the closed list. Opening options does not forward internal blur; keyboard commits restore trigger focus, while pointer commits produce a real native blur, including a same-value pick. Multiple/size listboxes stay native.
- Props: `React.ComponentProps<'…'> & VariantProps<…>` (and `asChild` via Slot where needed).
- Function components (not legacy `forwardRef` wrappers unless required).
- Project polish already baked in:
  - **Button:** `rounded-xl`, `active:scale-[0.96]`; primary inset/shadow is raw OKLCH (existing exception — do not add more raw color)
  - **Badge:** extra variants **`soft`** (`border-primary/25 bg-primary/10 text-primary`) and **`success`**
  - **Card:** `rounded-2xl`, `shadow-card`, titles `font-display`
  - **Sheet:** `@radix-ui/react-dialog`; blur overlay; titles `font-display`
- Accordion open/close: `animate-accordion-up/down` (tw-animate-css).

## ANTI-PATTERNS

- Importing full shadcn CLI dumps that fight existing token/radius choices without adapting.
- Using raw hex/OKLCH in primitives when a semantic token exists (`bg-primary`, `text-muted-foreground`, …). Button primary inset/shadow is the existing exception.
- Adding `navigation-menu.tsx` only because `@radix-ui/react-navigation-menu` is in package.json - dep is currently unused; header uses simple links + Sheet.
- Default-export UI components (break local style).
- RSC/`"use client"` patterns - this is a Vite SPA (`components.json` `rsc: false`).

## NOTES

- Keep the surface small; add a primitive when a real UI need appears.
