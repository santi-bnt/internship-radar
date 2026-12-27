# Cloud discovery and public catalog automation

## Flow in this branch

The existing GitHub Actions workflow is the periodic runner. It does not require a Render process or a developer computer to remain awake.

1. `high_priority` runs every six hours; `general` and `verification` each run daily. Those event definitions remain behind a closed release gate.
2. Actions checks the PostgreSQL catalog plus tracking and persistent-evaluation schema at Alembic revision `20261226_43`. It never calls `init_db()` or Alembic.
3. Discovery provisions/uses only the dedicated `AUTOMATION_USER_ID` account. `refresh_all_sources()` now scopes its profile, sources, targets, existing-job dedupe, and complete-board absence checks to that owner. Search execution has an advisory lock and rejects overlapping runs.
4. The existing source adapters normalize and verify listings. Due-source checkpoints, retry/backoff, cadence and the configured source batch limit remain persisted in PostgreSQL. Source failures do not prove a listing closed; unconfirmed status remains unknown.
5. Automation export uses an explicit public-field allowlist. It deduplicates normalized official URLs across source boards. New automated Industry listings are accepted only in Mexico, the United States or Canada; Research only in the United States or Canada. Unknown country and unsupported categories are excluded from new shared imports. Guadalajara ZMG uses the city list; the state name Jalisco alone does not imply ZMG.
6. The importer reuses an existing catalog identity for a normalized cross-source URL. It keeps the existing row ID and owner tracking relations, and the newer-evidence guard still prevents stale input from replacing later verification.
7. After import/sync, the same Actions run enqueues stale/missing `public-score-v3` evaluations and processes at most five 100-row batches. The queue is owner-scoped, versioned by profile/opportunity/algorithm and uses PostgreSQL leases, bounded retries and `SKIP LOCKED`. A later run can resume pending or expired-lease work. Unchanged evaluations are not recalculated.
8. Dashboard and Opportunities read the shared public projection and personalized persisted evaluations. Favorites, notes, applications, resumes and profiles remain in existing user-owned tables.

The standalone evaluation workflow remains manual-only and uses the same Actions concurrency group. Both internal Render schedulers stay false.

## Schedule gate and resource ceiling

The workflow has six scheduled slots per day and a ten-minute job timeout, for a theoretical maximum of 60 standard runner minutes/day (about 1,860 minutes in a 31-day month), before PR checks and retries. Each discovery run caps source processing at the existing configured source batch. Each scoring run caps processing at 500 evaluations. Review actual GitHub and Neon usage before activating a schedule.

The schedule condition requires both repository Actions variables:

- `ENABLE_PUBLIC_AUTOMATION=true`
- `PUBLIC_AUTOMATION_VALIDATED=catalog-43-scoring-live-verified`

The second value intentionally differs from the prior revision-42 sentinel. The variables were not changed by this work. Schedule entries remain inert until the operator completes the production activation checks and sets both values.

## Required Actions secrets

The existing workflow references:

- `DATABASE_URL`: the already approved Neon PostgreSQL connection string.
- `AUTOMATION_USER_ID`: a dedicated neutral automation identity.
- `PRIMARY_USER_ID`: the established personal owner ID used only as a deny-list and must differ from `AUTOMATION_USER_ID`.

Secret values are not logged. No values were inspected or changed here. Legacy email secrets are not needed for public tasks. Keep `SCHEDULER_ENABLED=false` and `SEARCH_SCHEDULER_ENABLED=false` in Render.

## Safe activation sequence (separate authorization required)

1. Review and merge the PR, then let the normal code deployment finish separately.
2. Confirm the deployed backend commit and the Neon branch/revision using read-only checks; require revision `20261226_43`, all five catalog/tracking/evaluation tables, expected constraints, and SELECT/INSERT/UPDATE privileges for the Actions role.
3. Confirm a recoverable Neon backup/restore point and verify that `AUTOMATION_USER_ID` differs from `PRIMARY_USER_ID`.
4. Run the manual `catalog_sync` or a bounded discovery task with `confirm_write=yes`, then confirm catalog counts, owner isolation, evaluation queue progress, and the public Opportunities/Dashboard response.
5. Only after those checks, set the two Actions variables above. Do not turn on either Render scheduler.
6. Observe a scheduled cycle and its source/evaluation counters, then review GitHub minutes and Neon compute/storage/transfer.

This branch has not written to Neon, started a production workflow, changed Actions secrets/variables, enabled schedules, or deployed Render/Vercel.

## Local and CI proof

`test_discovery_automation_scope.py` checks automation-owner isolation and exact Guadalajara ZMG classification. `test_public_opportunity_catalog.py` checks URL normalization, cross-source identity reuse and the geography/category matrix. `test_cloud_automation_postgres.py` runs against isolated PostgreSQL and exercises revision-43 preflight, import, two independent persistent evaluations, authenticated Dashboard/Opportunities endpoints and favorite isolation. GitHub Actions runs the PostgreSQL integration job plus the existing 512 MiB PR smoke workflow. No production data is needed by either job.
