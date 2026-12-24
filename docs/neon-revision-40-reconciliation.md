# Neon revision 40 reconciliation

## Finding

The production revision `20261112_40` belongs to the `santi-bnt/Intership_radar`
history. Its chain is `20261101_32` → `20261104_33` → `20261109_34` →
`20261110_35` → `20261110_36` → `20261110_37` → `20261112_38` →
`20261112_39` → `20261112_40`.

Revisions 34 through 40 are owner-specific profile/opportunity data operations.
They add or synchronize saved opportunities and statuses; they do not create,
alter, or drop tables, columns, indexes, constraints, or triggers. Revision 40
calls the old researched-opportunity saver for one verified profile. The exact
historical implementations must not be replayed against production: they can
write private job/profile/application state.

The official `santi-bnt/internship-radar` history removed those private bodies
and changed revision 41's parent from 40 to 33. That explains why a Neon row at
40 is rejected by the official preflight even though its version is genuine.

## Compatibility change in this PR

This branch restores IDs 34–40 as explicit no-op compatibility revisions with
their historical parent sequence. Revision 41 then depends on 40, and revision
42 remains dependent on 41. No private opportunity payload or data-writing
implementation is copied into the official repository. Alembic keeps one head
at 42. A database at 40 proceeds directly to 41 and 42; a database at 33
traverses the no-op compatibility IDs before the two additive catalog changes.

The audit command and the workflow's `audit` mode are strictly read-only. They
require Neon PostgreSQL, begin a read-only transaction, verify exactly one
revision-40 row, reject either catalog table if it already exists, compare
modeled tables/columns/types/nullability/defaults/indexes/foreign keys/unique
constraints/check constraints, and reject unexpected non-internal triggers.
They do not select profile or opportunity rows and do not print a connection
string.

## Production sequence after review

1. Dispatch `database-migrations.yml` from this branch with `mode=audit`.
   Continue only if it reports revision 40 and a complete schema match. Any
   mismatch, extra trigger, missing object, or different revision is a stop.
2. Before DDL, create and verify a recoverable Neon restore point or logical
   backup and confirm that it can be restored. Keep the backup outside Git.
3. Dispatch `mode=migrate`, `target_revision=20261222_41`,
   `confirm_apply=yes`, and `backup_confirmed=yes`. The workflow repeats its
   exact predecessor/table checks immediately before the additive migration.
4. Run a read-only preflight for `20261223_42`; continue only at revision 41
   with the catalog table valid and tracking table absent.
5. Dispatch `mode=migrate`, `target_revision=20261223_42`,
   `confirm_apply=yes`, and `backup_confirmed=yes`. Verify revision 42 and both
   table constraints before considering a separate catalog import.

No catalog import or schedule activation is part of this migration sequence.
The migrations do not update existing profile/job/application rows. Before any
catalog data is imported, downgrading to 40 drops only the two new public
catalog tables. After catalog or user-tracking rows are written, downgrade
would delete those rows; rollback then requires restoring the verified backup
or preserving and restoring those tables first.

## Alternatives rejected

- Stamping Neon to 33 or changing `alembic_version` manually would conceal the
  real applied history and risks replaying or duplicating personal backfills.
- Copying the original 34–40 migration bodies would replay private data writes
  on databases that do not already have them and could fail when the owner
  profile is absent.
- Leaving 41 attached to 33 keeps the current production revision unknown to
  Alembic and prevents a normal upgrade from 40.
