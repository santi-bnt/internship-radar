# Cloud discovery and multiuser automation

## Intended flow

GitHub Actions runs the shared discovery cycle once, exports only allowlisted public opportunity fields, upserts the shared catalog, queues public revalidation work, and processes durable personalized evaluations for eligible human profiles. Dashboard and Opportunities read the shared catalog and each signed-in user's stored evaluation. The workflow does not depend on Render being awake or on a local computer.

1. `high_priority` is scheduled every six hours. `general` and the combined legacy/public `verification` task are scheduled daily. All three remain behind the release gate described below.
2. Before public work, Actions requires PostgreSQL at Alembic revision `20261227_44`, the catalog, owner tracking, persistent evaluation and public revalidation schemas, and the required table privileges. It does not run `init_db()` or Alembic.
3. Discovery uses a reserved service identity, `service:internship-radar:public-discovery:v1`. It is not selected from a human account, cannot authenticate interactively, cannot own a resume/application profile, and is excluded from personal scoring. An incompatible old `AUTOMATION_USER_ID` override fails closed. `PRIMARY_USER_ID` is not read by the public automation job. Legacy manual jobs retain their separate primary-owner requirements.
4. Discovery provisions source definitions idempotently and runs the existing adapters once per cycle. Existing source cursors, cadence, bounded batches, and retry state remain in PostgreSQL. Normalization, geography, stable identity, and the public-field allowlist are applied before catalog upsert.
5. Reimport keeps stable public IDs and owner-scoped tracking. A stale JSON copy cannot replace more recent official evidence. `UNKNOWN` stays unknown without conclusive evidence.
6. Revision `20261227_44` creates a public-only durable revalidation queue and backfills one checkpoint for every current public opportunity. New or changed catalog rows are queued by version. Leased work is recoverable after an interrupted runner; inconclusive checks retain historical evidence timestamps but set current publication state to `unknown`.
7. Evaluation jobs are separate and owner-scoped. Actions discovers active account/profile/resume owners on each run, skips the service identity and profiles without substantive education plus capability evidence, and fairly allocates a 500-job enqueue budget across eligible users. Every result is versioned by profile, opportunity and `public-score-v3`; stale rows are recalculated incrementally. PostgreSQL `SKIP LOCKED`, unique constraints, leases and bounded retries prevent duplicate claims and allow recovery.
8. HTTP Dashboard and Opportunities requests only read the current persisted projection. They do not enqueue or score the whole catalog. Favorites, notes, applications, preferences, resumes and generated documents remain user-owned; public opportunity data remains shared.

New users are discovered from the existing `AuthorizedAccount`, `UserProfile`, and `ResumeProfile` records during the next Actions evaluation run. Account authorization/provisioning remains the existing application responsibility; the workflow does not grant access or invent profile data. An incomplete profile is shown as pending and gets no score until sufficient evidence is saved.

## Migration 44

Revision `20261227_44` depends on `20261226_43`. It adds `public_opportunity_revalidation_jobs` with a unique opportunity key, a public-catalog foreign key, constrained status/attempt fields, a ready-work index, and durable availability/lease/error timestamps. Its data backfill reads only `public_opportunities` and creates public verification checkpoints; it does not update profiles, resumes, private jobs, favorites, notes, applications, or prior catalog rows. Downgrade drops only the new queue table and index. Production migration remains a separate manually confirmed operation and has not been run by this branch.

## GitHub configuration and schedule gate

For public automation, the only required Actions secret is the existing `DATABASE_URL` for the approved Neon database. Do not add `AUTOMATION_USER_ID` or `PRIMARY_USER_ID` to the public job. The reserved service ID is resolved in code. The older legacy manual job still references its own `PRIMARY_USER_ID` and mail secrets; they are unrelated to shared discovery, catalog sync, public verification, and persistent scoring.

Scheduled execution requires both repository Actions variables:

- `ENABLE_PUBLIC_AUTOMATION=true`
- `PUBLIC_AUTOMATION_VALIDATED=catalog-44-multiuser-automation-ready`

This branch does not set or inspect those variables. The validation sentinel is new and must only be set after the production sequence below has been completed and separately authorized. Both Render variables `SCHEDULER_ENABLED=false` and `SEARCH_SCHEDULER_ENABLED=false` remain required so Render does not duplicate the cloud runner. The public workflow uses one non-cancelling concurrency group for all runs.

The current workflow has six schedule slots/day and a 10-minute cap each, so scheduled work has a theoretical upper bound of 60 runner-minutes/day (1,860 in a 31-day month) before PR checks/retries. That is a timeout ceiling, not measured usage. Per run, evaluation enqueue is capped at 500 and worker processing at 5 × 100. Public verification is capped at 500 enqueue candidates and 3 × 20 checks per daily run; the migration backfill's 1,412 existing catalog rows therefore needs about 24 successful daily verification runs at that fixed cap, minus rows that have not reached their next-check time. This is intentionally bounded; it is not a same-day verification promise. Review real runner duration and Neon compute/storage/transfer before opening the gate.

An isolated local Docker/PostgreSQL run processed 20,000 synthetic profile-opportunity evaluations at 10,000 catalog rows in about 4m21s (roughly 76 evaluations/second on that workstation). At 512 MiB, the 10,000-row container peaked at 234.3 MiB; the 30-minute API soak completed 43 cycles/129 requests, peaked at 234.3 MiB, had zero restarts and no OOM. Dashboard stats measured 474.8 ms with 34 SQL statements; geographic/research pages measured 116.4–368.8 ms. These figures validate the local synthetic path, not Neon or GitHub runner capacity. The production scheduler's 500 jobs/run × six slots/day is a 3,000 jobs/day enqueue/processing ceiling, so a 10,000-row catalog with 10 eligible users could take at least 34 days to clear a full initial backlog at the cap. New and stale work shares that budget; queue age and Neon usage must be observed before increasing it.

## Production activation checklist (not performed by this branch)

1. Review and merge the PR and let the existing Render/Vercel deploys finish under their normal controls.
2. Run the Neon migration workflow in `preflight` mode targeting `20261227_44`. Require exact predecessor `20261226_43`, complete revision-43 structures, no existing partial queue table, expected DDL permission, and a recoverable Neon restore point. Stop on any mismatch.
3. After separate migration authorization, run migration mode with both `confirm_apply=yes` and `backup_confirmed=yes`; then run the read-only preflight again. The migration is additive; do not stamp or skip revisions.
4. Verify the Actions role can select/insert/update the catalog, private tracking, evaluation and revalidation tables. Keep the Render schedulers false.
5. Manually dispatch `catalog_sync` with `confirm_write=yes` only if catalog synchronization is explicitly authorized. For the first discovery cycle, separately dispatch `high_priority` and then `general`, both with confirmation. For verification, dispatch `revalidate_public`; process only the bounded checkpoint batch. These jobs share concurrency and require the `DATABASE_URL` secret.
6. Confirm catalog unique count and geography, service identity marker, no human/service identity collision, per-user evaluation queue counts, a new public opportunity, one current score per eligible profile, and personal-row isolation. Confirm unknown publication states remain unknown.
7. Only after those checks, set both Actions variables above. Observe one schedule cycle and review work counters, duration, retries, queue age, Neon usage, and any Actions limit before retaining the gate. To stop automation, unset `ENABLE_PUBLIC_AUTOMATION` or set it to `false`; leave both Render scheduler flags false.

## Validation status

Focal backend tests and isolated PostgreSQL tests cover the service identity, migration chain, durable public verification, multiuser scoring, API isolation, retry recovery, and benchmark contracts. Local synthetic Docker/PostgreSQL smoke and full scale/soak results are recorded above; no production Neon capacity or GitHub Actions quota is inferred from them. The backend-wide suite was compared against the exact official `main` SHA and still has inherited failures, with two logging-capture failures appearing only in the full integrated run even though both pass focused. No GitHub Actions PR checks ran because the GitHub integration rejected PR creation with HTTP 403. This branch has not written to Neon, changed Actions secrets/variables, activated schedules, migrated production, or deployed services.
