"""Pending file deletions — the memory that keeps erasure honest.

Erasure deletes the person's rows first and their files after
(app/api/v1/account.py: a failed row transaction must never leave a
live user with a deleted CV). The moment the rows are gone, the rows
that held a file's storage key are gone too — so the key has to be
written somewhere durable BEFORE that commit, or a file that cannot be
deleted is orphaned with nothing pointing at it while the route reports
'erased'.

That somewhere is pending_file_deletions. Every function here runs on
the SERVICE session (SessionLocal): the table is a locked service table
(app/core/rls_sql.LOCKED_SERVICE_TABLES) — on Postgres a request
session can neither read nor write it, and the column is supabase_uid,
not user_id, precisely so no request session ever gets it handed back
by the own_rows policy.

A key is remembered once and leaves only when its file is deleted or
the storage service says the object does not exist. Remembering a key
that is already remembered — including two requests racing the same
re-upload — is a no-op, never an error.
"""

import logging

from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app.models import PendingFileDeletion

logger = logging.getLogger(__name__)


def remember_pending_deletion(uid, storage_key: str) -> bool:
    """Remember one storage key for one person.

    True when this call added the row; False when the key was already
    remembered (a no-op, not an error — a re-upload and an erasure, or
    two requests, can race the same file). Any other failure raises, so
    the caller can refuse to orphan the file it is about to lose track
    of.
    """
    if not storage_key:
        return False
    svc = SessionLocal()
    try:
        svc.add(PendingFileDeletion(supabase_uid=uid, storage_key=storage_key))
        try:
            svc.commit()
        except IntegrityError:
            # The unique key already has a row — exactly one wait per
            # object, however many paths led here.
            svc.rollback()
            return False
        return True
    finally:
        svc.close()


def remember_pending_deletions(uid, storage_keys) -> int:
    """Remember every distinct key, each in its own committed write:
    the erasure's rows must not die inside a transaction that a later
    key could still roll back. Returns how many keys this call added."""
    added = 0
    for key in sorted({k for k in storage_keys if k}):
        if remember_pending_deletion(uid, key):
            added += 1
    return added


def pending_deletions(uid) -> list:
    """Every key still remembered for this person — and nobody else's."""
    svc = SessionLocal()
    try:
        return [
            key
            for (key,) in svc.query(PendingFileDeletion.storage_key)
            .filter(PendingFileDeletion.supabase_uid == uid)
            .all()
        ]
    finally:
        svc.close()


def forget_pending_deletion(uid, storage_key: str) -> bool:
    """Forget one key: its file is gone, or it was never there. Returns
    True when a row was removed."""
    if not storage_key:
        return False
    svc = SessionLocal()
    try:
        gone = (
            svc.query(PendingFileDeletion)
            .filter(
                PendingFileDeletion.supabase_uid == uid,
                PendingFileDeletion.storage_key == storage_key,
            )
            .delete(synchronize_session=False)
        )
        svc.commit()
        return bool(gone)
    finally:
        svc.close()
