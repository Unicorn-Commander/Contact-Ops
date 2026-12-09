# Phase 4 Graph Deploy Runbook

## FalkorDB Bootstrap

1. Start or verify the shared FalkorDB instance from `FALKORDB_URL`.
2. Confirm each tenant row has `graph_mode='per_org_graph'` and
   `graph_name='contact_ops__<slug>'`.
3. Run the worker once, then start the continuous process separately from the
   API process.

## Backfill

```bash
cd backend
python -m scripts.backfill_graph --tenant=aaron-personal --dry-run
python -m scripts.backfill_graph --tenant=aaron-personal
python -m scripts.backfill_graph --tenant=aaron-personal
```

The second and third commands should produce identical node and edge counts
because all writes use `MERGE`.

## Monitoring

Alert when:

- `graph_sync_outbox` pending depth is above 1000 for more than 5 minutes.
- Any row reaches `graph_sync_dlq`.
- A pending row is past the retry ceiling, i.e.
  `SELECT count(*) FROM graph_sync_outbox WHERE status = 'pending' AND attempts > 5`
  is greater than 0 at once: its DLQ promotion is failing and being retried
  on every drain. The worker logs `graph_sync_dlq_promotion_failed` at error
  level and increments `contactops_graph_sync_dlq_promotion_failures_total{stage="failed"}`.
- A row is stranded in the terminal DLQ state, i.e.
  `SELECT count(*) FROM graph_sync_outbox o WHERE o.status = 'dlq' AND NOT EXISTS
   (SELECT 1 FROM graph_sync_dlq d WHERE d.outbox_id = o.id)` is greater than
  0 at once:
  DLQ promotion failed on every drain up to the ceiling (or the demotion
  itself failed), so the row sits `dlq` with no `graph_sync_dlq` entry and
  needs a human. The worker logs `graph_sync_dlq_promotion_exhausted` at
  error level and increments
  `contactops_graph_sync_dlq_promotion_failures_total{stage="exhausted"}`.
- FalkorDB ping fails from `contact_ops.agents.graph_sync.health`.

The two "at once" states above are not documented with a sustained-duration
window (unlike the pending-depth alert) because the drain schedule makes the
old wording untriggerable. The graph-sync drain is a Celery beat task
(`contact_ops.agents.tasks.run_graph_sync`) scheduled every minute with no
per-row backoff, so a row's `attempts` climbs one per minute. A pending row
past `attempts > 5` (which means DLQ promotion keeps failing) reaches the
terminal ceiling `PROMOTION_CEILING` (= MAX_ATTEMPTS + 3 = 8) within about
3 minutes of entering that state, so a `> 0 ... for 5 minutes` condition can
never fire. The orphan-dlq state is terminal by construction and persists
until a human intervenes, so the right signal there too is "the count is
non-zero now".

## Recovering an Orphaned-DLQ Row

The orphan-dlq state above (outbox row `status = 'dlq'` with no
`graph_sync_dlq` entry, terminal, never claimed again) is recovered by a
human, in one of two directions:

1. **Re-enter the DLQ** (preferred once the promotion failure is fixed, e.g.
   schema drift on `graph_sync_dlq`):
   ```sql
   INSERT INTO graph_sync_dlq (outbox_id, tenant_id, graph_name, entity_kind,
       entity_id, op, payload, attempts, last_error)
   SELECT id, tenant_id, graph_name, entity_kind, entity_id, op, payload,
          attempts, COALESCE(last_error, 'manual recovery')
   FROM graph_sync_outbox o
   WHERE o.id = '<outbox_id>' AND o.status = 'dlq'
     AND NOT EXISTS (SELECT 1 FROM graph_sync_dlq d WHERE d.outbox_id = o.id);
   ```
   `graph_sync_dlq.last_error` is NOT NULL, and a demoted orphan row can
   have `last_error IS NULL`: the demotion to pending on a failed
   promotion appends the promotion error with `coalesce(last_error, '')`,
   so a row whose graph error text was already empty (or that reached the
   state another way) carries NULL into its terminal 'dlq' state, and the
   INSERT above would abort with a not-null violation. The COALESCE makes
   the recovery land either way.
2. **Put the row back to `pending`** (when the graph write itself is fixed
   and the row should be retried by the drain). If the row is a current
   projection row (`payload->>'projection' = 'current_affiliations_v1'`),
   it re-enters the pending pool that the unique partial index
   `gso_current_projection_pending` (one pending projection row per
   `(tenant_id, entity_kind, entity_id)`) guards: check first that no
   other pending projection row exists for the same entity, or the UPDATE
   aborts with a unique violation:
   ```sql
   SELECT count(*) FROM graph_sync_outbox o2
   JOIN graph_sync_outbox t ON t.id = '<outbox_id>'
   WHERE o2.tenant_id = t.tenant_id
     AND o2.entity_kind = t.entity_kind
     AND o2.entity_id = t.entity_id
     AND o2.payload->>'projection' = 'current_affiliations_v1'
     AND o2.status = 'pending'
     AND o2.id <> t.id;
   ```
   (must be 0 for this same entity; pending projection rows of OTHER entities
   of the tenant do not collide with the index and must not block the
   recovery; otherwise fix or wait out that row first). Then:
   ```sql
   UPDATE graph_sync_outbox
   SET status = 'pending', attempts = 0, last_error = NULL
   WHERE id = '<outbox_id>' AND status = 'dlq';
   ```

Run either statement as the **admin/migration role** (the `MIGRATION_DATABASE_URL`
DSN, which holds `BYPASSRLS`), as `psql` in a single transaction with
`BEGIN;` ... `COMMIT;`. Do **not** run it as `contact_ops_app`: the app role
is RLS-bound to one tenant's GUC and both tables filter on
`tenant_id = current_tenant_id()`, so an app-role session for a different
tenant (or one with no GUC bound) matches 0 rows silently and the recovery
appears to succeed when it did nothing.

Check it worked, still as the admin role:

- for option 1: `SELECT count(*) FROM graph_sync_dlq WHERE outbox_id = '<outbox_id>'`
  must return 1, and the orphan-dlq query from the Monitoring section must
  return 0 for this row.
- for option 2: `SELECT status, attempts FROM graph_sync_outbox WHERE id = '<outbox_id>'`
  must return `pending`, `0`; the next drain (within one minute) claims the
  row again, and on success it ends `sent`.

## Tenant Deletion Gap

Phase 4 intentionally does not delete FalkorDB graphs when tenants are deleted.
The graph is retained for audit. A future ADMIN-only
`delete_tenant_graph(tenant_id, confirm_phrase)` tool must implement explicit
erasure.
