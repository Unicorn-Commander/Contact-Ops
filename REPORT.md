# REPORT 1422d4d2 (round 4)
## What changed
- `fc74b43` Merge origin/main (f8912bd, PR #42). Auto-merged, zero conflicts.
- `6432249` test(graph-sync): drop XFAIL_1422D4D2. Removed the marker definition
  plus all 7 sites in backend/tests/test_current_graph_projection.py; the
  parametrize site became a plain "relationship" string. No test logic or
  product code touched. Round-3 fixes (3a1a9e02, fc025c87) unchanged.
## Real cause (round 3, recap)
backend/contact_ops/agents/graph_sync/current_projection.py:52-65 (LINK).
FalkorDB 6.x (CI falkordb:latest) drops the whole result set when an
OPTIONAL MATCH on a relationship pattern precedes a property-filtered node
MATCH. LINK put the guard first, so on a clean projection the MERGE never ran:
len(rows) != 1 raised RuntimeError("current employment endpoints were not
projected") (line 274); worker.py re-raises it `from None`. Fix: reorder LINK
so the Person/Organization MATCHes precede the OPTIONAL MATCH guard. Same
atomic-refusal semantics (an unowned edge with the same id still blocks).
## The 7 tests and result
All were xfail(strict=True) via PR #42; now run plainly (no marker). All pass:
- test_real_graph_replay_updates_end_delete_and_foreign_fence
- test_concurrent_drainers_skip_and_source_update_is_not_lost
- test_duplicate_graph_route_refuses_all_writes
- test_same_id_unowned_collision_preserves_existing_graph[relationship]
- test_owned_node_with_unowned_incident_edges_refuses_deletion
- test_role_reassignment_reconciles_exact_endpoint
- test_atomic_write_guards_refuse_unowned_objects_without_preflight
## FalkorDB 4.18 (prod 4.18.9): reordered LINK correct?
Yes. Only clause order changes, not semantics: OPTIONAL MATCH / MATCH / WITH /
MERGE / collect() are supported OpenCypher, no version-gated behavior for this
pattern in 4.x or 6.x. MATCH is eager, so on 4.18 a missing endpoint
short-circuits the pipeline to 0 rows and project_current raises the identical
RuntimeError when len(rows) != 1; refusal is unchanged. The guard still works:
OPTIONAL MATCH yields [] when no edge has that id (all() over empty is true,
MERGE runs), and the owned/unowned filter still blocks unowned edges. Caveat:
reasoned from the query language + round-3 green run (CI 3a1a9e02 = 1025
passed), not a live 4.18.9 run.
## Left / follow-up
CI still uses falkordb:latest; pinning to production 4.18.9 is a separate
follow-up (Kit's note), not changed here.
## What Aaron must decide
Approve the CI image pin (production 4.18.9) as a separate follow-up PR.
