# Opportunity surface consistency

This change aligns the Dashboard's recommendation surfaces with the owner-scoped, deduplicated Opportunities projection. It does not copy the shared catalog into user-owned `jobs` rows, change production data, run migrations, or enable automation.

## Surface audit

| Surface | Existing source and scope | Consistency finding / result |
| --- | --- | --- |
| Dashboard landscape and counters | `GET /api/stats`; owner-scoped saved Jobs plus `public_opportunities` aggregates in `shared_opportunities.summary_for_owner` | Aggregate counts use URL deduplication for the public/private overlap. Personal favorite and application counts remain owner scoped. Open evidence now has a 30-day freshness limit. |
| Best profile matches | Previously `GET /api/stats`, which merged saved `JobAnalysis` results with public `PublicOpportunityEvaluation` results | The two score sources could disagree for the same posting. The Dashboard now takes its top six from the same filtered `/api/opportunities/page` response as Priority queue. The stats API uses the same ranking projection for its unfiltered summary. |
| Priority queue | Previously `GET /api/jobs` with `active=true`, `priority=true`, and `include_ineligible=true`; this returned only private Jobs and used `JobAnalysis` | This was the direct cause of the different listing set: the scope was a pinned/priority subset of private Jobs. It now uses `/api/opportunities/page`, the shared and private deduplicated projection, the current user's versioned persistent public evaluations, and the filters shown above it. |
| Opportunities | `GET /api/opportunities` and `/api/opportunities/page`; public shared rows plus owner-owned Jobs, with `public_opportunity_tracking` overlays | This remains the canonical opportunity projection. A private materialization matching a public URL keeps its private actions and notes, while its score is taken from that user's current public evaluation. A stale/missing public evaluation is shown as pending, never replaced with a previous legacy score. |
| Industry and Research | `program_type` filter on `/api/opportunities/page` over catalog category | Both are filters of the same projection, not separate catalogs. |
| Jobs | `GET /api/jobs`; owner-owned `jobs`, `job_analyses`, source-run membership and lifecycle state | This remains the private job pipeline used for source scans, lifecycle actions, and application preparation. It is explicitly labeled as saved/source-scan work on the Dashboard. It is not the shared catalog ranking endpoint. |
| Favorites | Private Job `opportunity_tracking` plus owner-keyed `public_opportunity_tracking` | Shared actions are keyed by `(owner_user_id, public_opportunity_id)`; they are not copied between users. The unified projection suppresses a duplicate public row when that owner already has a matching private materialization. |
| Applications | Owner-scoped `applications`; applying to a shared item materializes one private Job and syncs its application record | The application remains personal. Materialization is per selected opportunity, not a bulk copy of the catalog. |
| Sources and discovery | `company_sources`, `search_runs`, `search_run_jobs`, and private `jobs`; standalone `/api/opportunities/discover` returns unsaved suggestions | These are source-management and discovery workflows, not another shared catalog view. Search-run results intentionally contain only Jobs saved for that run; the UI says so. Discovery suggestions do not become public catalog records automatically. |
| Resume Studio | Owner-scoped ResumeProfile and generated resume records; per-opportunity flows use a private Job when required | Resume content remains private. The shared opportunity is materialized only when a user starts a job-specific flow. |
| Best Resume | Owner ResumeProfile and resume-generation service, selected for the active job/opportunity | This is a personal document workflow, not an independent opportunity ranking. |
| Public Catalog route | Previously `/catalog` fetched raw unaffiliated public rows without profile evaluation or tracking | The route now redirects to `/opportunities`; the raw API remains for compatibility and catalog operations. |

## Priority and ranking policy

- The main opportunities table uses the current owner/profile/algorithm/opportunity-version evaluation, descending by score, and places rows with no current score after scored rows. Pending and failed evaluations remain visible with an explicit status; no previous score is substituted for a stale public evaluation.
- Priority queue first honors a user pin or an explicit High/Very High personal priority. Those rows remain labeled as personally prioritized, including when evaluation is pending. Otherwise a current evaluated score ranks ahead of a pending score; the remaining factors are eligibility evidence, score band, deadline urgency, target-company match, current official verification, recency, and application state.
- `NOT_ELIGIBLE`, a closed/expired publication status, and a past deadline are excluded from Priority queue. `UNKNOWN` eligibility is not treated as incompatible or eligible; the item may appear with a review warning. Stale or absent official-open evidence is shown as unknown, never as currently verified open.
- Dashboard, the main table and geographic filters share the Mexico/ZMG classification and owner-scoped projection. The PostgreSQL workflow exercises these filters against an isolated service database.

## Causes and changes

1. Dashboard Best profile matches combined legacy private `JobAnalysis` scores with migration 43 `PublicOpportunityEvaluation` scores.
2. Priority queue used `/api/jobs` with `priority=true`, so it selected only saved private Jobs. Its scores were not necessarily for the same records shown in Best profile matches.
3. When a catalog posting was materialized privately, its legacy score could mask the current owner/profile/catalog-version score. The projection now overlays the current durable evaluation; if profile version, posting hash, algorithm version, or time validity does not match, it returns an unscored pending result. The scoring algorithm version is now `public-score-v3`, so existing v2 scores are durably re-queued and never shown as current while they await recomputation.
4. SQL country filtering now accent-folds Mexico and location fallback terms portably. Location-derived Mexico remains limited to explicit Guadalajara/Jalisco/Mexico text; an unknown location is otherwise left unknown.
5. `Open` requires evidence checked within the last 30 days and a non-empty evidence source. Older evidence projects as `Unknown`/pending and is excluded from Verified open. The source record itself is not changed. This cutoff is a display/verification policy, not a claim that the opportunity closed.
6. Dashboard now exposes persistent evaluation counts (`ready`, `pending`, `queued`, `processing`, `failed`) so an empty/unready ranking is distinguishable from a complete evaluation set.

`Saved` means the posting has a private Job/workspace record; `Favorite` is a separate owner-scoped boolean; `Applied` is the personal application lifecycle and is backed by `applications` when supported. None of these imply that the public posting is currently open. The Dashboard counters retain those separate meanings.

## Data and production limits

The tests exercise the tracked 1,412-row public fixture, including 44 Mexico rows, 22 Guadalajara search matches, and US/Canada filters. Those are local fixture results, not production measurements. The user-reported production totals (1,478 unique, 64 Mexico, 5 Guadalajara ZMG, 373 US, 290 Canada, 57 verified open, 1,250 pending, 0 favorites, 84 applications) were not independently queried in this environment. No Neon connection was available, so the current production counts, country normalization in live rows, evaluation queue sizes, and age distribution of live evidence remain unverified.

No workflow or schedule was enabled. Migration 43 remains unchanged; this branch adds no migration. Production activation still requires a separate reviewed deployment and read-only/live validation.

## Follow-up: discovery and automation (outside this PR)

Discovery remains separate from catalog display and ranking. The next change should connect the existing official-source discovery providers to the public catalog only after source-level validation and deduplication by stable identity, while preserving newer verification evidence on existing rows. It depends on the current public catalog schema, the idempotent catalog import contract, source credentials/rate limits where applicable, and the durable owner-scoped evaluation queue so newly imported rows are evaluated incrementally. Any scheduled runner must use the existing GitHub Actions controls, remain disabled until separately authorized, and must not call `init_db()` or act as the primary user. No discovery provider, credential, schedule, or production write is added here.
