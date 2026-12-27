# Opportunity surfaces: source and consistency audit

Status: implemented locally on `fix/dashboard-unified-priority`; no production data or schedules were changed.

Local screenshot evidence uses fictional, read-only preview data: [Dashboard and unified opportunity table](assets/dashboard-unified-synthetic.png). It demonstrates the unchanged dashboard structure, combined public/private projection, compact priority queue, category chips, geography controls, and current-evaluation display. It is not a production capture.

## Architecture

```mermaid
flowchart LR
  subgraph Shared[Shared public catalog]
    Catalog[public_opportunities]
    Eval[public_opportunity_evaluations<br/>owner + profile + catalog + public-score-v3]
    Queue[public_opportunity_evaluation_jobs<br/>durable incremental work]
  end
  subgraph Personal[Owner-isolated data]
    PrivateJobs[jobs + job_analyses]
    Tracking[public_opportunity_tracking<br/>favorites, notes, status, priority]
    Apps[applications]
    Profile[profile + resume profile]
  end
  Catalog --> Eval
  Profile --> Eval
  Queue --> Eval
  Catalog --> Projection[page_for_owner<br/>stable identity + canonical URL dedupe]
  Eval --> Projection
  PrivateJobs --> Projection
  Tracking --> Projection
  Projection --> Dashboard[Dashboard / main table]
  Projection --> Priority[Priority queue]
  Projection --> Browse[Opportunities / Industry / Research]
  PrivateJobs --> Jobs[Jobs / search-run lifecycle]
  Tracking --> Favorites[Favorites]
  Apps --> Applications[Applications]
  Profile --> Resume[Resume Studio / Best Resume / PDF]
  PrivateJobs --> Resume
```

The shared catalogue remains one set of public rows. Tracking, evaluations, applications, resumes, and private jobs remain owner-scoped. Public rows use their existing negative API IDs and private rows keep their positive IDs; canonical official URLs remove duplicate representations from a user's unified page. No catalogue copy is made per user.

## Surface matrix

| Surface | Before this correction | Source after correction | Status / scope |
|---|---|---|---|
| Dashboard Opportunity landscape | `/api/stats`, shared summary | `/api/stats` + catalog summary | Already shared; aggregate counts include public and deduplicated private rows. The Guadalajara metric now includes the owner's private ZMG rows too. |
| Dashboard Best profile matches | Repeated first six Priority rows | Removed as redundant | Top current score is in the preserved main table, whose default ordering is current score descending. |
| Dashboard Priority queue | Unified page but score-first; not selective | `/api/opportunities/page?sort=Priority&page_size=5` | Corrected. Ranking combines eligibility, current score, target company, deadline urgency, recent official evidence, personal priority, and application state; each card explains its reasons. |
| Dashboard Saved job pipeline | `/api/jobs`; private `JobAnalysis` only | `/api/opportunities/page`, server page size 50 | Corrected. Same deduplicated projection and public-score-v3 evaluation as Opportunities. Quick company filters remain. |
| Dashboard search-run banner | Owner-scoped SearchRun metadata | SearchRun remains contextual; unified table remains global | Source discovery lifecycle is still reachable under Jobs. A selected run no longer silently changes the main table to a private-only source. |
| Opportunities | Shared catalogue plus deduplicated private rows | `shared_opportunities.page_for_owner` | Already unified; Dashboard now consumes the same endpoint. |
| Industry / Research | Filters on Opportunities | `program_type` filter on the same page API | Already unified; Dashboard now includes the same filter. They are not separate pages in this branch. |
| Jobs | `/api/jobs`, owner-private lifecycle records and legacy score | `/api/jobs` | Intentionally remains the saved/search-run workspace for archive, applications, and source membership. A private row that deduplicates to a public row now receives the same current v3 score/eligibility and publication freshness as an owner-scoped response overlay; its stored legacy snapshot is not rewritten. It is not the shared-catalog browse surface. |
| Favorites | Owner's public tracking or private tracking | Existing owner-scoped favorite routes/tables | Unchanged; no cross-user sharing. |
| Applications | `/api/applications`, owner records | Existing owner-scoped applications | Unchanged. Applying to a public row still materializes only the selected row for that owner. |
| Sources / discovery | Sources, SearchRuns, SearchRunJobs, private Jobs | Existing private discovery flow | Unchanged; a source scan does not write into the shared public catalog. Public catalog import remains its allowlisted, evidence-aware path. |
| Resume Studio / Best Resume / PDF | Owner ResumeProfile and generated documents; selected private Job target | Existing APIs and owner data | Unchanged. Shared opportunity links resolve through `/api/opportunities/{negative-id}`; a selected public job may be materialized for a personal CV workflow. |
| Notifications / analytics | No dedicated UI route found; notification/settings APIs exist | Existing APIs | No UI integration was claimed or added. |

## Root cause and score interpretation

The Dashboard made three independent reads: `/api/stats`, `/api/jobs` for Saved job pipeline, and `/api/opportunities/page` for Priority queue. `main.py:list_jobs` only reads rows owned by the current user and their legacy `job_analyses`; it does not union `public_opportunities`. That explains a Mexico count in the shared summary while the old table could return zero. It also explains why the old table could show scores such as 79 while the public view showed 100/98/96: the code paths used different evaluation records and ranking rules.

The implementation now feeds the Dashboard table and Priority queue from the same `page_for_owner` projection. Public scores are accepted only when the owner/profile version, opportunity payload hash, `public-score-v3` version, and time validity match; stale or missing values remain pending. The Jobs workspace remains owner-private. If one of its private rows deduplicates to a public catalogue row, its list/detail response now adds the same current v3 score, eligibility, and current publication state as a response overlay; its stored `JobAnalysis` snapshot is not rewritten. A private-only saved job still uses its private `JobAnalysis` because persisting a public-catalog evaluation for it would require a new model/migration and would risk copying private information into shared storage.

An old open flag is not evidence of a current opening: public projection converts stale or unsupported evidence to `Unknown`. The main table likewise only labels an opportunity “Verified open” when its public evidence timestamp is within the current 30-day rule.

## Geography and filters

All Dashboard filters are server-side: query, minimum current score, recommendation, work model, eligibility (including likely/not eligible), posted date, company group, country, ZMG, and category. Mexico normalization accepts country aliases and a known Mexico location; ZMG requires an explicit municipality match (Guadalajara, Zapopan, Tlaquepaque, Tonalá, Tlajomulco, or El Salto). A generic Jalisco label no longer makes Puerto Vallarta a Guadalajara result. Country and metro can be used separately or together.

## Ranking and pagination

The main table requests a deterministic score order with a stable title tie-breaker and a server page size of 50. The browser never loads the full catalogue. The compact Priority queue is a different purpose-built ordering over the same projection: eligibility, score band, deadline (7/14-day windows), target-company membership, current official evidence/recent posting, personal priority, and applied state. Its labels say why each item was highlighted; unknown publication status is not called open.

PostgreSQL requires an explicit predictable ordering for repeatable `LIMIT`/`OFFSET` pages; see [PostgreSQL SELECT and LIMIT/OFFSET](https://www.postgresql.org/docs/current/sql-select.html). The public-source boundary follows the distinction in official ATS docs between public job-board postings and authenticated applicant data: [Greenhouse Job Board API](https://docs.greenhouse.io/job-board), [Lever Postings API overview](https://hire.lever.co/developer/support). As a focused open-source reference, [Riminder/jobcurator](https://github.com/Riminder/jobcurator) documents normalization, hash-based deduplication, and diversity-aware selection of job feeds; it is a data-processing reference, not a substitute for this app's per-user access controls.

## Remaining boundaries

- This is local implementation and isolated-test evidence; no live Neon query, production screenshot, or production count was performed. Production activation/deployment remains a separate authorized step.
- The Jobs page is deliberately a private lifecycle workspace, while Dashboard and Opportunities are the shared browse surfaces. Its private-only filters should not be interpreted as catalogue-wide filters.
- Existing public evaluations are persistent and incremental, but a newly queued job is not a completed score. The UI surfaces pending state rather than calculating all 1,412 scores in an HTTP request.
- We did not enable GitHub schedules or Render schedulers, change credentials, run a migration, or write to production.
