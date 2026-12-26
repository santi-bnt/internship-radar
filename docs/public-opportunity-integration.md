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

Automated backend tests cover the full 1,412-row fixture, the 44 Mexico rows, 22 Guadalajara search matches, 356 United States rows, 291 Canada rows, API pagination, summary consistency, profile-specific scoring, unknown verification status, user-isolated favorites/applications, idempotent materialization, and bounded SQL query counts. A synthetic cache regression also runs at 1,412, 5,000 and 10,000 rows and checks that a summary followed by a filtered page does not score rows again. Frontend tests cover country normalization; lint, typecheck and production build are also run for the PR.

### Measured local performance

Measurements were collected on 2026-12-26 with synthetic rows in an in-memory SQLite test database and one synthetic authenticated profile. “Cold summary” includes projecting and scoring the whole catalog. “Warm page” is a Mexico-filtered 24-item page immediately after the summary, in the same process. RSS is the measured working-set increase from just before projection; the peak column is the new process high-water increase during projection. These are local measurements, not production Render timings.

| Rows | Cold summary | Warm filtered page | Current RSS increase | Peak RSS increase |
| ---: | ---: | ---: | ---: | ---: |
| 1,412 | 3.269 s | 0.047 s | 8.40 MiB | 8.40 MiB |
| 5,000 | 11.568 s | 0.198 s | 22.25 MiB | 25.39 MiB |
| 10,000 | 23.226 s | 0.457 s | 36.94 MiB | 49.05 MiB |

The bounded process cache is capped at 10,000 evaluations, keyed by owner, catalog payload hash and profile/resume update timestamps. An owner profile-version change clears that owner's stale entries, and concurrent misses for the same key share one calculation. The profile-version index is capped at 4,096 owners. SQL narrows country and program-type candidates before page scoring. The dashboard summary selects only fields used for its aggregates and retains only six best and six recent public items instead of building a second full projected catalog. Cold scoring remains linear and the cache is process-local; a process restart causes a cold summary. Persistent scoring was not adopted because it would add per-user database rows, invalidation rules and write load for a calculation that can be recomputed exactly.

## Render Free memory and request stability

The official Render plan documentation lists the `0.5c-512mb` compute tier and exposes the deployed SHA as `RENDER_GIT_COMMIT` ([Render default environment variables](https://render.com/docs/environment-variables)). The Docker command keeps one Uvicorn process, caps concurrent requests at four by default, and uses a five-second keep-alive. Resume/PDF generation is serialized by default. These limits provide backpressure; clients can receive HTTP 503 while the instance is saturated.

Startup now defers OpenAI, pypdf, Jinja2, APScheduler, search orchestration, source adapters and revalidation imports until those features are explicitly used. A lightweight middleware reports request duration, route template, request correlation ID, active request count, SQL statement count, process RSS/HWM, cgroup current/peak/limit and code version. It never logs query strings, request bodies, credentials, CV contents or candidate identity.

The memory soak is a manual-only GitHub Actions workflow. It creates a disposable PostgreSQL service, creates synthetic profiles and public opportunities, runs the backend image with a Docker `512m` memory cap, and tests 1,412, 5,000 and 10,000 rows before a 30-minute synthetic API run. It exercises geographic/category filters, per-profile scoring, favorite/note/application isolation, Resume Studio, Best Resume, KOSPIE analysis and generated PDF downloads. It requires an explicit `yes` confirmation and has no production secrets or Neon host. The local Docker daemon was unavailable during this change, so no 512 MiB PostgreSQL soak result is claimed. Run the manual workflow after reviewing the branch and before approving Render Free capacity. The report artifact contains only synthetic aggregate metrics.

The soak client signs each synthetic identity with the same audience, purpose, internal-secret header and HMAC secret as the isolated backend. Identity tokens expire after 90 seconds, below the backend's 120-second maximum, and are regenerated for each request. Failure paths write a partial JSON report with phase, sanitized error, last available container memory, failed route/status/request ID, and cleanup result before the container is removed.

The cold import was measured in separate Python 3.12 processes on Windows with the same dependencies before and after the lazy-import changes: RSS rose from 17.47 MiB to 134.40 MiB in 1.337 s before, and from 17.23 MiB to 106.75 MiB in 0.775 s after. This is a 27.65 MiB lower post-import working set (20.6%) and 0.562 s faster import (42.0%) on that host. It is not a Render/container measurement. The 1,412/5,000/10,000 scoring timings above came from an earlier SQLite benchmark and are not PostgreSQL evidence.

The code path gives a credible explanation for additional memory demand after PR #8: `/api/stats` now includes shared-catalog scoring and `/api/opportunities/page` builds the same owner projection; both previously materialized full public ORM rows and projected dictionaries. The five-minute Render OOM cannot be causally attributed to that path without the service's deploy logs, cgroup samples and request IDs. Render Free remains **NO-GO for claiming the target is met** until the isolated 512 MiB/30-minute PostgreSQL workflow passes and a coordinated production observation confirms no restart.

### Existing automation audit and activation gate

The repository workflow already defines `high_priority` every six hours, plus daily `general` and `verification` schedules. It has a 10-minute job timeout, a shared non-cancelling concurrency group, and sets both internal Render scheduler flags to false. Scheduled runs require both repository variables `ENABLE_PUBLIC_AUTOMATION=true` and `PUBLIC_AUTOMATION_VALIDATED=catalog-42-live-verified`. A read-only GitHub Actions metadata check found no repository Actions variables; the schedule gate is therefore closed. The only Actions secret currently listed is `DATABASE_URL`.

The public automation job also reads `AUTOMATION_USER_ID` and `PRIMARY_USER_ID` from Actions secrets; neither is currently listed. The separate legacy manual job references `RESUME_EMAIL`, `NOTIFICATION_EMAIL`, `SMTP_USERNAME`, `SMTP_PASSWORD` and `SMTP_FROM_EMAIL`, none of which are currently listed. Those legacy secrets are not needed by the four public tasks (`high_priority`, `general`, `verification`, `catalog_sync`). Secret values were not read or displayed.

After production is separately validated, configure the two missing public-task secrets in **Repository → Settings → Secrets and variables → Actions → Secrets**. Use the existing automation service identity for `AUTOMATION_USER_ID` and the established owner identity for `PRIMARY_USER_ID`; do not put profile or Neon credentials in variables. Confirm `DATABASE_URL` still points to the validated Neon branch. Only then add the two repository variables under **Variables** with the exact gate values above. To run a public task manually, use **Actions → Public opportunity automation → Run workflow**, select one of the four public tasks and set `confirm_write` to `yes`. No cron gate or secret was changed as part of this PR.

With six scheduled task slots per day and a 10-minute timeout each, the theoretical ceiling is 60 runner minutes/day (about 1,800 per 30 days). GitHub Free currently lists 2,000 included standard-runner minutes/month for private repositories, so that worst-case schedule leaves only about 200 minutes for CI and other workflows. Actual task durations must be monitored in Actions. Neon Free currently includes 100 CU-hours, 1 GB storage and 5 GB public transfer per project/month; scheduled activity also wakes the database, so monitor Neon usage before opening the cron gate. Render Free services spin down when idle and share 750 instance hours per workspace/month; this keeps the app remotely accessible but does not provide an always-awake backend. See [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions), [Neon plans](https://neon.com/docs/introduction/plans) and [Render free services](https://render.com/docs/free) for current limits.

This change contains no migration, catalog import, scheduler activation, production write, or deployment. Production behavior must be confirmed after the PR is reviewed and separately authorized for release.
