"""The launch-gate waitlist (docs/marketing/launch-plan.md §0.3).

People who arrive after SIGNUP_CAP seats are taken wait here, in order
of arrival (id — an autoincrementing Integer primary key — IS the
position). The table deliberately holds NO email address and NO name:
a waiting person has no account yet, so the only personal fact kept is
the Supabase uid the seat will eventually be keyed on — everything
else is Supabase's to forget when the identity is deleted (AC-5).

The column is supabase_uid, NOT user_id, on purpose: tests/test_units
requires every table with a user_id column to be covered by the RLS
own_rows policy (readable by request sessions), and this table must be
readable by NOBODY through the Data API — it is a locked service table
(app/core/rls_sql.LOCKED_SERVICE_TABLES), written only by the admission
gate on the service session.
"""

from sqlalchemy import Column, DateTime, Integer, Uuid

from app.core.orm import Base
from app.core.timeutil import utc_now


class SignupWaitlist(Base):
    __tablename__ = "signup_waitlist"

    # Arrival order: monotonic, gaps allowed (a person leaving only sets
    # left_at — AC-5 — so ids never shift under the people behind).
    id = Column(Integer, primary_key=True)
    supabase_uid = Column(Uuid, nullable=False, unique=True)
    joined_at = Column(DateTime, nullable=False, default=utc_now)
    # NULL while waiting; set when the person deletes their account while
    # still in line — the waitlist tombstone that turns their still-valid
    # Supabase token into 401s instead of a re-queued place.
    left_at = Column(DateTime, nullable=True)

    def __repr__(self):  # pragma: no cover
        return f"<SignupWaitlist {self.supabase_uid} pos=? left={self.left_at}>"
