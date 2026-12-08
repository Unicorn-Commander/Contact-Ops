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

## Tenant Deletion Gap

Phase 4 intentionally does not delete FalkorDB graphs when tenants are deleted.
The graph is retained for audit. A future ADMIN-only
`delete_tenant_graph(tenant_id, confirm_phrase)` tool must implement explicit
erasure.
