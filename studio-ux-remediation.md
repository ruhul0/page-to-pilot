# Studio UX Remediation

## Goal
Make the Studio truthful, accessible, responsive, and fast to operate without disrupting production jobs.

## Tasks
- [x] Correct series workflow completion/current states → Verified production shows the approved pilot as complete without a stale quality hold.
- [x] Consolidate production progress rendering → Verified one renderer exposes queue position, lanes, stage, elapsed time, and semantic progress.
- [x] Replace the mobile sidebar toggle with an accessible drawer interaction → Added focus containment, Escape, backdrop, focus return, and `aria-expanded`.
- [x] Improve mobile forms and episode-table overflow → Added 16px controls, horizontal overflow affordance, and compact secondary actions.
- [x] Add operational KPIs, active jobs, review queue, and connection health to the workspace dashboard → Verified live production and attention panels above the fold.
- [x] Reduce repeated episode actions to primary + overflow → Verified Open remains primary and secondary controls use a native disclosure.
- [x] Preserve channel context when entering shared pages → Shared navigation carries explicit channel context and provides a return action.
- [x] Run build, syntax, authenticated route, keyboard, reduced-motion, and responsive checks → Next.js build and JavaScript syntax pass; live authenticated dashboard, series, progress, actions, and shared context verified.

## Done When
- [x] The dashboard answers “what needs attention now?” without entering a channel.
- [x] Workflow and live progress never present conflicting or incomplete state.
- [x] Core navigation and episode operations work at desktop and mobile widths with keyboard and screen reader semantics.

## Notes
Ship in small deployable commits; production rendering jobs must continue unaffected.
