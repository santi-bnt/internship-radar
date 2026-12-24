# Public opportunity integration

This integration keeps `public_opportunities` as a shared, read-only source of public posting facts. Per-user assessment and workflow state stays in `public_opportunity_tracking` and the existing owner-scoped application tables. A shared posting is materialized into one owner's `jobs` workspace only after that user opens the CV/application action; repeated requests reuse the same tracked job.

## Section audit

| Application section | Existing source before this change | Integrated behavior | Status / boundary |
| --- | --- | --- | --- |
| Dashboard | `/api/stats` aggregated private jobs and applications | Adds `opportunity_catalog` summary from the same deduplicated projection used by Opportunities: unique totals, country/category, Guadalajara ZMG, verified-open and unverified counts, personal favorites, best matches and recent items | Integrated. Legacy search run counters remain owner-specific. |
| Opportunities | Public and private projection was already available through `/api/opportunities`; the page loaded the entire result | Uses `/api/opportunities/page` for server-side filter, sort and pagination over the unified projection. A request failure displays an error and no longer claims the result set is empty | Integrated. The API evaluates the 1,412-row catalog once per request; personal scoring is cached by owner, row payload, profile and resume versions. |
| Opportunity details | Shared catalog detail endpoint and per-user overlays | Existing detail route supports shared negative IDs; assessment/favorite/status remains owner-scoped. Official URLs and evidence provenance remain visible | Integrated. |
| Industry / Research | No separate Industry or Research pages were found | Existing `program_type` filters classify shared rows as Industry Internship, Research Internship, or Fellowship according to catalog category | Integrated in Opportunities; no duplicate pages added. |
| Favorites | No separate Favorites page was found; Opportunities has a favorites filter | Shared favorites use `(owner_user_id, public_opportunity_id)` tracking; private favorites retain existing tracking | Integrated and isolated per user. |
| Applications | Existing application list and lifecycle use owner-owned jobs | Applying to a shared posting materializes one job for that owner, creates/updates only that owner's application and reuses the materialization on repeat | Integrated. No public row is copied for users who do not select the action. |
| Resume Studio / CV tailoring | Existing resume flows require an owner-owned job | The detail action materializes a shared posting into the current user's existing job workspace and links to its resume workflow | Integrated by explicit transition. Existing CVs and profiles are not rewritten. |
| Legacy Jobs (`/api/jobs`) | Personal saved/discovered jobs | Remains the owner-scoped lifecycle/search workspace. Public catalog rows are surfaced by Opportunities and Dashboard; selected rows enter Jobs through the idempotent materialization path | Deliberate boundary: negative public IDs are not passed into legacy job mutation routes. |
| Search / discovery | Personal SearchRuns, saved jobs and manual discovery | Manual opportunity discovery excludes URLs already in the shared catalog and the owner's saved jobs | Partially integrated. Source refresh and legacy search continue to produce owner-scoped jobs. Scheduled search remains disabled. |
| Notifications | Owner notification records and settings API; no dedicated notifications page found | Notification listing is explicitly scoped to the authenticated owner | API boundary corrected; no new UI added. |
| Analytics | No standalone analytics page or additional opportunity analytics consumer was found | Dashboard summary is the existing opportunity analytics surface | No separate analytics page exists to integrate. |
| Public Catalog | Existing supplemental public-only route | Retained for its current purpose; Opportunities is now the main personalized catalog surface | Existing route retained, not duplicated. |

## Identity, deduplication and privacy

The shared row keeps its stable catalog identity and is represented to the existing Opportunities UI with a negative `id`. Private jobs continue using positive IDs. For a given owner, canonical official URLs already present in that owner's job list suppress the shared duplicate. Shared tracking is unique per owner and public row. A materialized row records its owner-specific job ID and later requests reuse it.

Public-company, title, description, location, category, URL, dates and evidence remain shared. Favorite, notes, status, priority, eligibility assessment overrides and application records remain owner-scoped. The user-specific profile evaluation is calculated for the requesting owner only and cached by profile/resume update time plus public payload hash; it is never written into the public catalog.

Unknown posting status or missing verification evidence remains `Unknown`. Dashboard's `public_verified_open` only counts rows with an open status, a verification timestamp and an evidence source.

## Validation and limits

Automated backend tests cover the full 1,412-row fixture, the 44 Mexico rows, 22 Guadalajara search matches, 356 United States rows, 291 Canada rows, API pagination, summary consistency, profile-specific scoring, unknown verification status, user-isolated favorites/applications, idempotent materialization, and bounded SQL query counts. Frontend tests cover country normalization; lint, typecheck and production build are also run for the PR.

The page endpoint currently bounds response size but builds the owner projection in application memory because per-user scoring and deduplication span both the shared catalog and legacy jobs. Cached scoring avoids recalculating unchanged rows. This is suitable for the reviewed 1,412-row catalog; if the catalog grows substantially, move canonical URL filtering and non-personal criteria into SQL and consider persisted, versioned scoring without changing the shared/private ownership model.

This change contains no migration, catalog import, scheduler activation, production write, or deployment. Production behavior must be confirmed after the PR is reviewed and separately authorized for release.
