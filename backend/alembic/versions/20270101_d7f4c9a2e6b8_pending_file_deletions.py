"""Erasure completeness: the pending_file_deletions table

Revision ID: d7f4c9a2e6b8
Revises: b8d2f4a6c1e3
Create Date: 2027-01-01

Deleting an account deletes the person's rows first and their CV files
after (a failed row transaction must never leave a live user with a
deleted CV). When a file then cannot be deleted, the rows that held its
storage key are already gone — nothing points at the object any more,
it stays stored for good, and the route has just answered 'erased'.

This table is the memory that closes the gap: the erasure writes every
key it is about to orphan BEFORE the rows die, and a key leaves the
table only when its file is deleted or the storage service says the
object does not exist. A re-upload whose replaced file could not be
deleted remembers its key here too.

  - id INTEGER PRIMARY KEY;
  - supabase_uid UUID NOT NULL, indexed — whose file this is, the key an
    erasure retry selects by. Deliberately NOT user_id: test_units
    requires every table with a user_id column to carry the RLS own_rows
    policy (readable by request sessions), and this table must be
    readable by nobody but the service session.
  - storage_key NOT NULL, UNIQUE — one row per object, however many
    paths led to it;
  - created_at NOT NULL.

RLS: pending_file_deletions joins rls_sql.LOCKED_SERVICE_TABLES
(deny-all for anon/authenticated, owner-bypassed) — applied here with
the same idempotent ensure_rls pass every table-adding migration uses.
"""

import sqlalchemy as sa

from alembic import op
from app.core.rls_sql import ensure_rls, remove_rls

revision = "d7f4c9a2e6b8"
down_revision = "b8d2f4a6c1e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pending_file_deletions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("supabase_uid", sa.Uuid(), nullable=False),
        sa.Column("storage_key", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("storage_key", name="uq_pending_file_deletions_storage_key"),
    )
    op.create_index(
        "ix_pending_file_deletions_supabase_uid",
        "pending_file_deletions",
        ["supabase_uid"],
    )
    ensure_rls(op.get_bind())


def downgrade() -> None:
    remove_rls(op.get_bind())
    op.drop_index(
        "ix_pending_file_deletions_supabase_uid", table_name="pending_file_deletions"
    )
    op.drop_table("pending_file_deletions")
    # remove_rls stripped EVERY table's policies; the tables that remain
    # still need theirs (ensure_rls skips tables that no longer exist).
    ensure_rls(op.get_bind())
