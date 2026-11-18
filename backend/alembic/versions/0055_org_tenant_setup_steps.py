"""tenants.org_storage_ready_at / org_billing_ready_at: org setup is resumable.

Revision ID: 0055
Revises: 0054
Create Date: 2026-11-18

An org's first-member setup has two external steps after the tenant and the
admin membership commit: Garage buckets and the billing customer. Either can
fail transiently. Before this migration nothing recorded whether they had run,
so a replay saw an existing tenant and skipped both for good (DESK-241 3).

  * ``org_storage_ready_at timestamptz NULL`` and ``org_billing_ready_at
    timestamptz NULL`` on ``tenants``. NULL means "not done yet"; the onboard
    path retries every NULL step and stamps it only after the step succeeded.
    The original creator stays ``tenants.owner_user_id`` (set once by
    ``provision_org_workspace``); a retrying member never changes it.

Safety for the running old app (additive only):
  * ADD COLUMN of a nullable column with no default is a catalog-only change;
    no row is rewritten and the old ORM, which names its columns, ignores them.
  * No UPDATE, no backfill, no new constraint. Existing rows stay NULL, which
    only the new org path reads, and only for tenants that carry an org id.
  * Downgrade drops exactly the two columns.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0055"
down_revision: str | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS org_storage_ready_at timestamptz")
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS org_billing_ready_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS org_billing_ready_at")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS org_storage_ready_at")
