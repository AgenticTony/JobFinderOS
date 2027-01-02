"""Storage keys whose file could not be deleted yet — remembered so
erasure can come back for them.

A GDPR erasure deletes the person's rows first and their files after
(see app/api/v1/account.py: a failed row transaction must never leave a
live user with a deleted CV). When a file then cannot be deleted — the
bucket answers 5xx, the network drops — the rows that held its key are
already gone, and nothing anywhere points at the object any more: it
stayed stored for good, and the route had just answered 'erased'.

This table is the memory that closes that gap. BEFORE the rows die, the
erasure writes every storage key it is about to orphan here, on the
SERVICE session, in its own committed transaction. A CV upload writes
down, before the profile moves off it, the key of the file it replaces
(unless an open draft still uses that file), and the new file's key
when the upload fails before the profile points at it. A draft that is
generated again writes down the CV it stops pointing at. A key is
forgotten only once its file is deleted, or the storage service says
the object does not exist — so the person's next erasure call (and
nobody else's) retries exactly what is left. A remembered key may still
be in use (one of two drafts on the same CV can move on while the other
keeps it), so nothing but the file's deletion drops a row.

The column is supabase_uid, NOT user_id, on purpose: tests/test_units
requires every table with a user_id column to be covered by the RLS
own_rows policy (readable by request sessions), and this table must be
readable by NOBODY through the Data API — it is a locked service table
(app/core/rls_sql.LOCKED_SERVICE_TABLES), written only by those paths
on the service session.
"""

from sqlalchemy import Column, DateTime, Integer, String, Uuid

from app.core.orm import Base
from app.core.timeutil import utc_now


class PendingFileDeletion(Base):
    __tablename__ = "pending_file_deletions"

    id = Column(Integer, primary_key=True)
    # The person whose file this is — the key an erasure retries by.
    supabase_uid = Column(Uuid, nullable=False, index=True)
    # The storage key ("<bucket>/<object path>" or a local path). Unique:
    # one object is waited for once, no matter how many paths led to it.
    storage_key = Column(String(500), nullable=False, unique=True)
    # When the key was first remembered — the operator's "how long has
    # this been sitting there" when a person never retries.
    created_at = Column(DateTime, nullable=False, default=utc_now)

    def __repr__(self):  # pragma: no cover
        return f"<PendingFileDeletion {self.storage_key} uid={self.supabase_uid}>"
