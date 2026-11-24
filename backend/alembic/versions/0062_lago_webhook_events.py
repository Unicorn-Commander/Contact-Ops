"""lago_webhook_events: dedupe Lago webhook deliveries (CNT-LAGO-2).

Revision ID: 0062
Revises: 0061
Create Date: 2026-11-23

Lago retries failed deliveries and may deliver the same event more than once.
Without dedup, a replayed (or redelivered) ``subscription.created`` would
re-run the tier write and emit a duplicate audit event. This table records the
first-seen key of each Lago event so a duplicate is acked as a no-op (HTTP 200)
without re-applying the entitlement change.

Key derivation: prefer the Lago event id (``body["id"]``) when present; fall
back to the SHA-256 hex digest of the raw request body. The key is a 64-char
SHA-256 hex string in either case, so the column width is fixed.

CNT57-R2-4: ``first_seen`` is refreshed by the ON CONFLICT UPDATE when a key
reappears after 24h (treated as new). Rows older than 7 days are pruned on
every write; the ``first_seen`` index makes that prune a fast range scan.

No tenant column: the event id is globally unique in Lago and the dedup is a
platform-level nonce store (same pattern as ``provisioning_jti`` and
``voice_consent_jti_used``), so no RLS is needed. Unlike those, it is written
only by the admin role (CNT57-R5-2), so the runtime ``contact_ops_app`` role
holds no privilege on it.

Downgrade drops the table.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS lago_webhook_events (
            event_key  text PRIMARY KEY CHECK (length(event_key) = 64),
            first_seen timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS lago_webhook_events_first_seen_idx "
        "ON lago_webhook_events (first_seen)"
    )
    # CNT57-R5-2: only the admin (BYPASSRLS migration) role touches this table;
    # the webhook claims, and prunes, on the admin engine in the same
    # transaction as the plan-tier write. The runtime role needs nothing, so it
    # gets nothing: the explicit REVOKE also undoes the SELECT/INSERT/UPDATE/
    # DELETE that 0017's ALTER DEFAULT PRIVILEGES grants on every new table.
    op.execute("REVOKE ALL ON lago_webhook_events FROM PUBLIC")
    op.execute("REVOKE ALL ON lago_webhook_events FROM contact_ops_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS lago_webhook_events")
