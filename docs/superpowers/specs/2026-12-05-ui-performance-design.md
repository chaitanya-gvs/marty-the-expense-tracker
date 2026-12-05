# UI Performance & Scroll-Stability Fixes

**Date:** 2026-12-05 · **Scope:** frontend only (`frontend/`)

## Problem
Clicks/edits on the Transactions page feel slow and the list jumps (scrolls to
top / elsewhere) after actions. Servers are healthy (backend ~2 ms, all
containers idle), so the cause is client-side.

## Evidence
1. **Cache wipe → table unmount → scroll reset.** Structural mutations
   (`useCreateTransaction`, `useSplitTransaction`, `useDeleteTransaction`,
   bulk delete, ungroup) call `queryClient.removeQueries(["transactions-infinite"])`.
   Data becomes `undefined`, the table swaps to its loading state, unmounts, and
   scrollTop is lost; then every loaded page is refetched sequentially
   (backend log: one `group-expense` → `GET page=1..7`).
2. **No virtualization.** `@tanstack/react-virtual` is installed but unused;
   `transactions-table.tsx` renders all loaded rows (hundreds, each with inline
   category/tag editors). Any state change (e.g. keyboard focus) re-renders all.
3. **Per-row mount animation** (`fadeSlideIn`) on every row; replays on remount.
4. **Keyboard nav** uses `scrollIntoView({behavior:"smooth", block:"center"})`
   after a timeout, re-centering on every arrow press and fighting refetch renders.

## Changes (each its own commit; behaviour-preserving)
1. **Stop wiping the cache.** Replace `removeQueries` on transaction lists with
   `invalidateQueries`, so the existing rows stay mounted (keepPreviousData /
   stale data) while fresh data loads in place. Scroll position is preserved.
2. **Keyboard scroll.** Instant scroll, only when the focused row is outside the
   viewport, `block: "nearest"`.
3. **Virtualize the table body** with `@tanstack/react-virtual`. One virtual item
   = one transaction (+ its date header + expanded group members), rendered as its
   own `<tbody>` (valid HTML, keeps `table-fixed` column widths). Spacer rows keep
   scroll height. Dynamic measurement for variable heights. Keyboard focus scrolls
   via `virtualizer.scrollToIndex`. Remove the per-row mount animation.

## Non-goals
Backend changes; redesigning optimistic updates (single-row edit is already
optimistic); fixing the unrelated `pgbackups` crash loop (reported separately).

## Verification
`npm run lint`, `npm run build` (type check), plus manual browser check by user:
scroll after group/delete, keyboard Arrow/Enter/Tab navigation, expanded
grouped expenses, multi-select, infinite scroll to bottom.

## Risks
Virtualization + keyboard nav + expanded groups are the interaction-heavy
parts; mitigated by landing it last, separately revertable.
