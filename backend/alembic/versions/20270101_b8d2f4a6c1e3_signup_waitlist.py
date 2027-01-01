"""Launch gate: the signup_waitlist table

Revision ID: b8d2f4a6c1e3
Revises: c4e6a8b2d0f3
Create Date: 2027-01-01

docs/marketing/launch-plan.md §0.3 — a hard signup cap (SIGNUP_CAP, 50
by default in production) with a queue behind it. People who arrive
after the cap is reached wait in signup_waitlist, in order of arrival:

  - id INTEGER PRIMARY KEY (autoincrement) — the arrival order itself;
    a person leaving only sets left_at, so ids never shift under the
    people still behind them.
  - supabase_uid UUID NOT NULL UNIQUE — the only personal fact kept. A
    waiting person has no account yet, so there is no email or name to
    store: the identity lives in Supabase until a seat opens. The
    column is deliberately NOT user_id: test_units requires every table
    with a user_id column to carry the RLS own_rows policy (readable by
    request sessions), and this table must be readable by nobody but
    the service session.
  - joined_at NOT NULL / left_at NULL — left_at is the waitlist
    tombstone set when a waiting person deletes their account (their
    still-valid token then 401s and nobody's position drops except by
    everyone behind moving up).

RLS: signup_waitlist joins rls_sql.LOCKED_SERVICE_TABLES (deny-all for
anon/authenticated, owner-bypassed) — applied here with the same
idempotent ensure_rls pass every table-adding migration uses. This
migration's ensure_rls is also where an already-deployed production
database loses the authenticated role's INSERT and UPDATE on users
(the Data API round the cap): the revoke is part of the grant section,
which always re-asserts.
"""

import sqlalchemy as sa

from alembic import op
from app.core.rls_sql import ensure_rls, remove_rls

revision = "b8d2f4a6c1e3"
down_revision = "c4e6a8b2d0f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signup_waitlist",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("supabase_uid", sa.Uuid(), nullable=False),
        sa.Column("joined_at", sa.DateTime(), nullable=False),
        sa.Column("left_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("supabase_uid", name="uq_signup_waitlist_supabase_uid"),
    )
    ensure_rls(op.get_bind())


def downgrade() -> None:
    remove_rls(op.get_bind())
    op.drop_table("signup_waitlist")
    # remove_rls stripped EVERY table's policies; the tables that remain
    # still need theirs (ensure_rls skips tables that no longer exist).
    ensure_rls(op.get_bind())
