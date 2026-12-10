# Persona Hub web app

React 18, Vite 5 and TypeScript (strict), built as static files for Cloudflare Pages. Data with
TanStack Query, tables with TanStack Table and TanStack Virtual, routes with React Router 6
(lazy page chunks). Styling is the approved prototype's plain CSS with custom properties; no
utility framework. The font (IBM Plex Sans and Mono) is self-hosted through `@fontsource`, so
the only server the browser talks to is the Supabase project.

How to run it locally is in the root `README.md` ("Running the app locally").

## Folder layout

| Path | What |
|---|---|
| `src/main.tsx` | Start-up: fonts and styles, config, sign-in client, API client, render |
| `src/app/router.tsx` | Every route. Screens not built yet show `pages/ComingLater.tsx` |
| `src/app/App.tsx` | Providers (Query, auth, router); clears the cache when the user changes |
| `src/api/types.ts` | Arguments and results of every `api` function, written from the SQL |
| `src/api/functions.ts` | `api.<function_name>(args)`: one line per database function |
| `src/api/client.ts` | HTTP to PostgREST (`/rest/v1/rpc/<fn>`, `Content-Profile: api`; `app` tables with `Accept-Profile: app`) |
| `src/api/errors.ts` | The only place SQLSTATEs and HTTP codes become `AppError` kinds |
| `src/api/queries.ts` | QueryClient with the retry policy, query keys, the shell and Home hooks |
| `src/api/keyset.ts` | `useKeysetList` for `{rows, next_cursor}` lists with "Load more" |
| `src/auth/` | `AuthClient` interface, Supabase Google sign-in, guard logic; `dev/` is the dev sign-in |
| `src/shell/` | Sidebar, profile block, top bar, data-age line, Look control, search box |
| `src/components/` | Shared parts (below) |
| `src/pages/` | Pages: `home/`, sign-in, no access, not found, route error, area guard |
| `src/pages/lead/` | The lead page: facts, promises (marking), Overview (story, quotes, objections, calls), Activity (keyset), persona playbook; rules in `logic.ts` |
| `src/pages/admin/`, `src/pages/ops/` | Admin (sections by role in `sections.ts`, in-page confirmation in `common.tsx`) and Ops; both wrap themselves in `RequireArea` |
| `src/lib/` | Formatting (IST dates, numbers), labels for codes, Leads URL helpers |
| `src/state/writeGate.ts` | Writes paused while maintenance is on |
| `src/styles/` | `tokens.css` and `hub.css` (ported from the prototype), `app.css` (additions) |
| `e2e/` | Playwright tests against the dev stack |
| `scripts/check-dist.mjs` | Fails if a build contains any trace of the dev sign-in |

## Adding a screen

1. Create `src/pages/<area>/<Name>Page.tsx` that exports the page as `Component`
   (`export { LeadsPage as Component };`).
2. In `src/app/router.tsx` replace the route's `element: <ComingLater ... />` with
   `lazy: () => import("../pages/<area>/<Name>Page")`.
3. Start the page with `<PageHeader title=... sub=... />` (it sets the document title and moves
   focus to the h1 after navigation). Use `useCurrentUser()` for the signed-in user (`api.me()`).
4. Admin and Ops pages wrap their content in `<RequireArea area="admin">` or `area="ops"`.
   The database checks the role again on every call; this only gives a clear page.
5. Every block that loads data shows a loading, an empty and an error state (see below).

Routes already reserved: `/leads`, `/leads/:leadId`, `/personas`,
`/personas/:pid`, `/calls`, `/calls/:callId`, `/search?q=`, `/admin`, `/ops`.
The Leads URL mirrors `list_leads` filters: build links with `leadsHref(filters, sort)` and read
them with `parseLeadsSearch(location.search)` (`src/lib/leadsLink.ts`). Home already links with
it (`/leads?todo=today`, `/leads?pa=7&todo=promise`, `/leads?stages=going_quiet`,
`/leads?pod=...`, `/leads?buckets=dcd&buckets=fu`). The working leads (statuses dcd, fu, int,
ni; Home's "My leads" / "Team leads" figure) are `workingLeadsHref()`. The old `/my-leads`
address redirects there (replacing the history entry) with its filters and sort kept
(`myLeadsTarget`). The formatted-date filter is `entry_month=m0|m1|m2|m3_older|none` or
`entry_from=YYYY-MM-DD&entry_to=YYYY-MM-DD`; month names and buckets always come from the server's
dates (`src/lib/entryDate.ts`), never from the browser clock.

## Calling an API function

```ts
import { api } from "../api/functions";
import { useQuery } from "@tanstack/react-query";
import type { AppError } from "../api/errors";

const lead = useQuery<OpenLead, AppError>({
  queryKey: ["open_lead", leadId],
  queryFn: ({ signal }) => api.open_lead({ p_lead_id: leadId }, { signal }),
});
```

- Argument names are the SQL names (`p_lead_id`). Results are typed in `types.ts`.
- To add or change a function: edit its type in `types.ts`, then one line in `functions.ts`.
  Functions that write use `write(...)` there, which refuses the call while maintenance is on.
- Errors arrive as `AppError` with `kind`: `not_authorised`, `session_expired` (the client
  refreshes once, then signs out), `rate_limited` (queries retry after 30 s and 90 s),
  `not_found` (also outside scope), `invalid_input` (`code` names it, e.g. `invalid_cursor`),
  `maintenance`, `invalid_state`, `network` (retried three times), `server`.
  `<ErrorBlock error={e} onRetry={...} />` shows the right words.
- Keyset lists: `useKeysetList(key, (cursor, signal) => api.list_leads({..., p_cursor: cursor}, { signal }))`
  gives `rows`, `total`, `hasNextPage`, `fetchNextPage`, `isFetchingNextPage`; a refused cursor
  restarts from the first page.
- Writes: `useMutation` with `api.mark_promise(...)`, and disable the control with
  `useWritesPaused()`. Mutations never retry.
- Persona names come only from the database (`usePersonaNames()`), category and objection
  labels from `app.taxonomy_label` (`useTaxonomyLabels()`). Never write a persona name, quote
  or real figure into the code, tests or fixtures.

## CSS conventions

- `tokens.css` holds every colour, for Dark (default) and Bold (`<html data-finish="bold">`).
  Use the tokens (`var(--tx)`, `var(--s1)`, `var(--line)`, ...); never a literal colour.
- `hub.css` is the prototype's stylesheet, ported as is (changes are marked `production:`).
  Reuse its classes before adding new ones; put additions in `app.css`. Leads,
  Search, Recent calls and Personas keep theirs in `lists.css`, imported by those pages.
- Persona colour appears only in the persona mark and the persona mix chart. No pills (status
  is a dot and text, `StatusDot`; only "Overdue" is a tinted tag), no KPI cards (one stat band),
  no count-up animation, sentence case, no em dashes in copy.
- Labels must never be cut off: `e2e/app.spec.ts` ("no clipped labels") checks 1024, 1280,
  1440 and 1920 wide in both looks. Add new screens to it.

## Shared components

| Component | Use |
|---|---|
| `PageHeader` | Breadcrumbs, h1, subtitle, actions; sets the title, focuses the h1 |
| `Card` | Panel with heading, subtitle, actions; `flush` for edge-to-edge tables |
| `StatBand`, `Stat` | The stat band (figure, label, one line of context, optional link) |
| `DataTable` | `.dt` table on TanStack Table: row header, row links, sort buttons, `virtual={{ maxHeight, estimateRowHeight }}` rows, `footer` with keyset "Load more" |
| `FilterBar`, `SearchFilter`, `SelectFilter`, `CheckboxTreeFilter` | The leads toolbar parts; the tree is the "Lead status" checkbox panel with Check all and Clear |
| `Tabs`, `TabPanel` | Tabs with the sliding indicator and arrow-key movement |
| `PersonaMark`, `PersonaChip` | The square persona mark (colour and icon from the code number) and mark plus name; `low="Provisional"` for the dashed mark |
| `StoryBlock` | The labelled AI summary on the lead page: "Story so far", "after call N on <date>", what changed, "Not updated after the latest call", and "AI summary of the calls. The quotes below are the evidence." |
| `StatusDot` | Status as dot and text |
| `RankBars`, `StackBar` | The prototype's ranked bars and 100% bar with legend |
| `LoadingBlock`, `EmptyState`, `ErrorBlock` | Loading, empty and error blocks (`page` for whole pages) |
| `TipHost` | Tooltips for any element with `data-tip="Title|line|line"` (mounted in the shell) |

## Sign-in

`src/auth/types.ts` is the interface. Production uses Supabase Auth with Google (PKCE; supabase-js
stores and refreshes the session). With `VITE_DEV_SIGNIN=1` in development or test mode the
dev sign-in replaces it: `/signin` lists the seeded synthetic accounts from the dev stack. The
dev code lives only in `src/auth/dev/`, is imported only from `src/auth/index.ts` behind
`import.meta.env.MODE !== "production"`, `vite.config.ts` fails a production build that loads
it, and `src/auth/dev/exclusion.test.ts` plus `npm run check:dist` check the built files.

## Tests

- `npm test`: Vitest (jsdom). Error mapping, API client and retry policy, auth guard, data-age
  line, profile block, links, story block, the shell and Home against an in-memory API
  (`src/test/fakes.tsx`, `renderApp(path, { api, auth })`), and the production-build check.
- `npm run e2e`: Playwright against the dev stack (start it first). Signs in as a PA, a manager,
  leadership, an admin and a person with no role through the dev sign-in, and compares the
  figures on screen with what the API returns for the same user (`e2e/stack.ts` `rpcAs`).
  Seeded accounts: `synthetic.advisor001`, `synthetic.manager001`, `synthetic.leader001`,
  `synthetic.admin001`, `synthetic.norole` (all `@example.test`).
  A test that writes puts things back. Where the API has no undo (a promise mark; a retired
  program fact), `e2e/db.ts` `sql(...)` runs one cleanup statement through Python and psycopg
  against the dev database (`HUB_TEST_DATABASE_URL` in CI, else the local Postgres on 54329).
- `SCREENS=1 npx playwright test screens` writes screenshots of Home for each role, both looks
  and four widths to `test-results/screens/`; `SCREENS=1 npx playwright test screens-lists` does
  the same for Leads, Search, Recent calls and Personas (`SCREEN_DIR` moves the files).
- Two people running the end-to-end tests at once on one machine: give each run its own dev
  server and output folder (`HUB_E2E_PORT=5184 npx playwright test --output <folder>`), or one
  run stops the other's server and clears its results.
