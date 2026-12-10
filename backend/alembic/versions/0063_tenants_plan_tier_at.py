"""tenants.plan_tier_at: ordering watermark for the Ops-Center plan write (CO-PAID-TIER-1 F3).

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-10

Ops-Center re-sends the workspace upsert on every plan change, and two sends
can arrive out of order. The provisioning route stamps the verified token's
``iat`` here when it writes ``plan_tier`` and only applies a later write whose
``iat`` is newer than or equal to it. NULL means no Ops-Center write yet (always
apply). The operator CLI and the Lago webhook leave it unchanged.

Nullable, no default, no backfill: existing rows read NULL. The column is
covered by the existing table-level grants and RLS on ``tenants``.

Downgrade drops the column.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS plan_tier_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS plan_tier_at")
