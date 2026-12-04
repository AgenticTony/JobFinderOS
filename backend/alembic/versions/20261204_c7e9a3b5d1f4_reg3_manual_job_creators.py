"""REG3 — the manual_job_creators table (who pasted a manual job).

Revision ID: c7e9a3b5d1f4
Revises: f5a3c7d9e1b2
Create Date: 2026-12-04

The PIPE-16 scope gate skips manual jobs for every user, including
their own creator — manual pastes carry blank or loose locations by
design, so the creator's own entry never reached their matching
(REG3, beta review 2026-08-30 IV.5). Exempting them requires knowing
WHO created the job, and that fact is personal, not shared-pool: a
created_by column on job_postings would have made one tenant's paste
visible bookkeeping for every other tenant and dragged the shared
table into per-user grants. This table is the outcome_proposals/
feedback shape instead — per-user rows under the own_rows RLS policy:

  job_posting_id  INTEGER, PRIMARY KEY, FK job_postings.id
                  ON DELETE CASCADE — a purged posting takes its
                  creator row with it;
  user_id         users.id's Uuid type, NOT NULL, FK users.id with NO
                  on-delete action, indexed. No action is deliberate:
                  erasure TOMBSTONES the users row (MIG-WO2) instead of
                  deleting it, and /account/delete removes these rows
                  explicitly in its children-first commit.

RLS follows the WO-31 ai_jobs pattern: upgrade() creates the table then
calls ensure_rls(op.get_bind()) — the layer is idempotent and
replay-safe (missing tables are skipped), so the new own_rows policy
and request-session grants land in the same migration. downgrade()
drops the policy layer first, drops the table, then re-runs ensure_rls
to restore policies for the tables that remain.

Existing jobs get NO creator row: there is no way to know who pasted
them, and a guessed row would exempt the wrong user's window. No
backfill, deliberately.
"""

import sqlalchemy as sa

from alembic import op

from app.core.rls_sql import ensure_rls, remove_rls

revision = "c7e9a3b5d1f4"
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
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id"),
            nullable=False,
            index=True,
        ),
    )
    ensure_rls(op.get_bind())


def downgrade() -> None:
    remove_rls(op.get_bind())
    op.drop_table("manual_job_creators")
    ensure_rls(op.get_bind())
