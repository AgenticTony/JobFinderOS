"""Erasure completeness — purge the personal rows of already-erased users.

Revision ID: f5a3c7d9e1b2
Revises: e6b2a8d4c0f9
Create Date: 2026-12-03

DELETE /api/v1/account/delete takes five more tables with the account as
of 2026-12-03: outcome_proposals, gmail_scan_state, feedback, ai_usage
and ai_jobs. Users erased BEFORE that date still hold rows in them —
ai_usage has been covered by the route only since 2026-08-31, the other
four since today — and every one of those rows is personal data whose
owner is already gone: erasure leaves a tombstone (email
erased-{uid}@deleted.invalid, is_active=false) that carries nothing
identifying, so the tombstone is how an already-erased user is
recognised here. Live users match neither half of that predicate and are
untouched.

outcome_proposals is deleted FIRST: its application_id is a non-null FK
to applications with no ON DELETE action, and a pre-fix erasure may
still hold that user's applications rows too, so deleting proposals
after applications would violate the constraint on Postgres.

Data only — no schema is touched and no other row is. downgrade() is a
deliberate no-op: deleted personal data is not restored.
"""

import sqlalchemy as sa

from alembic import op

revision = "f5a3c7d9e1b2"
down_revision = "e6b2a8d4c0f9"
branch_labels = None
depends_on = None

# Lightweight table shapes, deliberately NOT the ORM models: a migration
# must describe the schema as the revision it runs against, not as
# today's metadata.
_USERS = sa.table(
    "users",
    sa.column("id", sa.Uuid()),
    sa.column("email", sa.String),
    sa.column("is_active", sa.Boolean),
)

# Deletion order matters: outcome_proposals.application_id references
# applications, so it goes before anything that might remove those.
_USER_KEYED_TABLES = (
    sa.table("outcome_proposals", sa.column("user_id", sa.Uuid())),
    sa.table("gmail_scan_state", sa.column("user_id", sa.Uuid())),
    sa.table("feedback", sa.column("user_id", sa.Uuid())),
    sa.table("ai_usage", sa.column("user_id", sa.Uuid())),
    sa.table("ai_jobs", sa.column("user_id", sa.Uuid())),
)


def upgrade() -> None:
    erased = sa.select(_USERS.c.id).where(
        _USERS.c.is_active.is_(False),
        _USERS.c.email.like("erased-%@deleted.invalid"),
    )
    for table in _USER_KEYED_TABLES:
        op.execute(sa.delete(table).where(table.c.user_id.in_(erased)))


def downgrade() -> None:
    """No-op: deleted personal data is not restored (GDPR erasure is
    irreversible by design — re-inserting it would require keeping a
    copy, which is exactly what erasure exists not to do)."""
