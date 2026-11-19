"""provisioning_jti: an Ops-Center service token is accepted once.

Revision ID: 0058
Revises: 0057
Create Date: 2026-11-19

Contract D P1. Every call Ops-Center makes to /api/v1/provisioning carries an
HS256 service token with a unique ``jti`` and a 60-second lifetime. The guard
stores each ``jti`` with the time the token stops being accepted and refuses a
second use, so a captured token cannot be replayed inside its lifetime.

  * ``provisioning_jti (jti text PRIMARY KEY, expires_at timestamptz NOT NULL)``
    with an index on ``expires_at`` for the prune the guard runs on every
    accepted call (rows past their expiry can no longer be replayed anyway).
  * No tenant column and no person data: a service nonce store, so no RLS.
    ``contact_ops_app`` may SELECT, INSERT and DELETE; nothing else is granted.

Safety for the running old app (additive only): a new table nothing existing
reads or writes. Downgrade drops it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS provisioning_jti (
            jti        text PRIMARY KEY CHECK (length(jti) BETWEEN 1 AND 255),
            expires_at timestamptz NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS provisioning_jti_expires_at_idx "
        "ON provisioning_jti (expires_at)"
    )
    op.execute("REVOKE ALL ON provisioning_jti FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, DELETE ON provisioning_jti TO contact_ops_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS provisioning_jti")
