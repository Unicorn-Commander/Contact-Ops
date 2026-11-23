"""voice_consent_jti_used: consent tokens are single-use (CNT-VC-2).

Revision ID: 0061
Revises: 0060
Create Date: 2026-11-23

``enroll_voice`` consumes a short-lived consent token. ``verify_consent_token``
only proves the token was signed by us and is unexpired; it says nothing about
whether the consent it names is still active or whether the token has already
been spent. A leaked or replayed token could therefore enroll a person whose
consent was revoked, or enroll the same consent more than once.

This table closes that gap. ``enroll_voice`` (mcp/tools/voice_match_admin.py)
loads the ``voice_consent`` row the token's ``jti`` names, requires it belongs
to the request's person and tenant and is active, then claims the ``jti`` here
with ``INSERT ... ON CONFLICT DO NOTHING`` in the same transaction as the
fingerprint write. The first enroll inserts the row and proceeds; a replay
finds the row already present, gets no row back, and is refused before any
voice sample or Qdrant point is written.

Additive only: one new table nothing existing reads. The table is not
tenant-scoped (the ``jti`` is a platform-wide unique consent id and the
claims that matter are enforced in application code), so it needs no RLS.
Downgrade drops the table.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0061"
down_revision: str | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_consent_jti_used (
            jti       uuid PRIMARY KEY,
            used_at   timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("REVOKE ALL ON voice_consent_jti_used FROM PUBLIC")
    op.execute(
        "GRANT SELECT, INSERT ON voice_consent_jti_used TO contact_ops_app"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS voice_consent_jti_used")
