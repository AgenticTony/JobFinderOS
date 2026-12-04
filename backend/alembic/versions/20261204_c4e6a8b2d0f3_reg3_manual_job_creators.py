"""REG3: manual_job_creators — who created a manual job.

Revision ID: c4e6a8b2d0f3
Revises: f5a3c7d9e1b2
Create Date: 2026-12-04

REG3 (beta review IV.5, P2, live-confirmed): a manual job carries a
blank or loose location by design — the user pasted it from a site we do
not scrape — so the PIPE-16 scope gate skipped the creator's OWN job:
invisible, unapprovable. The attempted blanket exemption for source
'manual' was reverted because it also admitted every OTHER user's manual
entries into this user's AI window (the exact spend leak the gate exists
to stop). The real fix is provenance, and it lives in its OWN table
rather than a job_postings column: job_postings is the SHARED pool, and
a per-user fact must never widen its row.

Shape:
  - job_posting_id INTEGER PRIMARY KEY, FK job_postings.id ON DELETE
    CASCADE — one creator per posting (a manual create is one user's
    act), and the row is meaningless without its job.
  - user_id Uuid NOT NULL, FK users.id with NO ON DELETE action, indexed
    — the outcome_proposals/feedback convention: erasure TOMBSTONES the
    users row rather than deleting it, so the CASCADE never fires and
    DELETE /api/v1/account/delete removes these rows explicitly.

Existing jobs get no row: there is no reliable source for who created
the manual postings that already exist, so a backfill would be a guess.
A manual job with no creator row is gated exactly as before (REG3's
exemption is opt-in per creator row).

RLS: user-owned (rls_sql.USER_TABLES gains manual_job_creators), same
own_rows policy and request-session grants as every other user-owned
table, applied with the WO-31 migration's pattern: ensure_rls is
idempotent and re-applied per boot by init_db.
"""

import sqlalchemy as sa

from alembic import op
from app.core.rls_sql import ensure_rls, remove_rls

revision = "c4e6a8b2d0f3"
down_revision = "f5a3c7d9e1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "manual_job_creators",
        sa.Column(
            "job_posting_id",
            sa.Integer(),
            sa.ForeignKey("job_postings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("job_posting_id"),
    )
    op.create_index(
        "ix_manual_job_creators_user_id", "manual_job_creators", ["user_id"]
    )
    ensure_rls(op.get_bind())


def downgrade() -> None:
    remove_rls(op.get_bind())
    op.drop_index("ix_manual_job_creators_user_id", table_name="manual_job_creators")
    op.drop_table("manual_job_creators")
    # remove_rls stripped EVERY table's policies; the tables that remain
    # still need theirs (ensure_rls skips tables that no longer exist).
    ensure_rls(op.get_bind())
