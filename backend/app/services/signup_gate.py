"""The launch-gate admission decision (docs/marketing/launch-plan.md §0.3).

One door: app.users.get_authenticated_user, on a person's first signed-in
request (no users row yet). Everything in here runs on the SERVICE
session (SessionLocal) the caller opens — never on the request session:

  - counting seats means reading OTHER people's users rows, and the
    request session is row-level-secured on Postgres (it sees only the
    caller's own row — counting there would admit everyone in
    production while SQLite tests pass green);
  - INSERT on users is revoked from the authenticated role (the Data
    API bypass of the cap), so the mirror row can only be created as
    the table owner;
  - signup_waitlist is a locked service table — no request session can
    read or write it at all.

The whole decision — take the admission lock, count the seats, read the
queue, write the users row with its Profile row, or the waitlist row —
is ONE transaction on that service session. The lock is a write to a
named system_locks row ("INSERT ... ON CONFLICT DO NOTHING" to make the
row exist, then an UPDATE that pins the row lock until COMMIT), which
serializes concurrent first requests on both SQLite (the write lock
serializes writers) and Postgres (the row lock queues the UPDATEs).
One other write queues behind the same lock: the waitlist tombstone a
waiting person's erasure sets (app.api.v1.account), so an admission can
never slip between that erasure's identity delete and its tombstone.
People who already hold a seat never reach this module: their request
answers from the users row alone (app.users checks before calling).

DEBUG=true with SIGNUP_CAP unset means no cap: first sight keeps
today's semantics exactly (no counting, no lock, no queue — the
savepoint/adopt race guard still applies).
"""

import logging
import uuid

from fastapi import HTTPException, status
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Profile, SignupWaitlist, User

logger = logging.getLogger(__name__)

# The named system_locks row every admission takes. Not a TTL claim like
# the hunt lock — the row lock only needs to live from the write to the
# COMMIT of the admission transaction; the row itself is just the pin.
ADMISSION_LOCK_NAME = "signup_admission"


class WaitlistedError(Exception):
    """A person is over the cap and has joined the queue.

    Not an HTTPException: the body carries more than FastAPI renders for
    one ({detail, code, position}), so app.main registers a handler that
    answers 403 with the full JSON. Carries the uid so the one route
    that accepts a waiting person (DELETE /api/v1/account/delete) can
    serve them without re-deriving who they are.
    """

    def __init__(self, uid: uuid.UUID, position: int) -> None:
        self.uid = uid
        self.position = position
        self.detail = (
            "The beta is full — you are on the waiting list at position "
            f"{position}. Nothing is lost: a seat opens up for the people "
            "ahead of you first, and you get in the moment one reaches you."
        )
        super().__init__(self.detail)


def first_signin(svc: Session, user_id: uuid.UUID, email: str, request) -> User:
    """First sight of a person, on the caller's SERVICE session.

    Admitted → the mirror row (email from the token, sentinel password),
    its Profile row and the post-commit onboarding drip — the same
    side-effects first sight always ran, exactly once. Refused →
    WaitlistedError (joined the queue) or 401 (a tombstoned waitlist
    row, or an email that already belongs to another users row — today's
    refusal, kept ahead of the cap so it cannot be waited out).

    Returns the User attached to `svc` when the person turns out to
    already have a row (the mirror-race loser adopts the winner's row
    and runs NO side-effects).
    """
    existing = svc.get(User, user_id)
    if existing is not None:
        # Seated already (a concurrent request of this same person won
        # the race, or the row predates the gate): never refused.
        return existing

    # A waitlist row with left_at set is the waitlist tombstone: this
    # person deleted their account while waiting. Their Supabase token
    # stays signature-valid up to ~1h — same window the users tombstone
    # covers for account holders — and every request in it must 401 and
    # create nothing, not even a new place in line.
    row = _waitlist_row(svc, user_id)
    if row is not None and row.left_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Today's other refusal, kept ahead of the cap: a new identity whose
    # email already belongs to ANOTHER person's users row can never be
    # admitted (the insert would violate the unique constraint), so they
    # get the same 401 immediately instead of a queue position they could
    # never use. Erasure redacts the holder's email, so the collision
    # clears itself the moment the account dies.
    #
    # `id != user_id` is load-bearing: a concurrent request of this SAME
    # person may commit their own row between the miss above and this
    # query (no snapshot spans the two on either backend), and without
    # the exclusion that row reads as a "duplicate" — a false 401 on the
    # exact burst TestMirrorRace pins. Their own row is not a collision;
    # the flow below adopts it (cap-less) or returns it (under the lock).
    email_owner = (
        svc.query(User)
        .filter(User.email == email, User.id != user_id)
        .first()
    )
    if email_owner is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    cap = settings.signup_cap()
    if cap is None:
        # No cap (development/tests, SIGNUP_CAP unset): today's path —
        # create the account, no counting, no lock, no queue.
        return _create_account(svc, user_id, email, request)

    # --- the capped critical section: one transaction, one at a time ---
    take_admission_lock(svc)

    # Re-read under the lock — the pre-lock view may be stale by a
    # concurrent request of this same person. The users row first: a
    # person who just won a seat through their other request must be
    # refused nothing (and must not be queued behind people who will
    # never move because their row no longer means anything).
    seated = svc.get(User, user_id)
    if seated is not None:
        svc.rollback()  # release the lock; nothing to write
        return seated
    row = _waitlist_row(svc, user_id)
    if row is not None and row.left_at is not None:
        # The tombstone landed between the pre-lock check and this lock:
        # the person deleted their account while waiting, and their
        # erasure's local half (account._leave_waitlist) committed
        # before we got in. Same answer as the pre-lock check, and the
        # admission lock is what makes the two agree — without it this
        # request would admit a person whose erasure is about to answer
        # (or has just answered) 200 'erased'.
        svc.rollback()  # release the lock; nothing to write
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    seats = (
        svc.query(User).filter(User.is_active.is_(True)).count()
    )
    if row is not None:
        # left_at is NULL here (the tombstone was checked above and is
        # never unset). Position = 1 + the people still waiting ahead.
        ahead = (
            svc.query(SignupWaitlist)
            .filter(
                SignupWaitlist.left_at.is_(None),
                SignupWaitlist.id < row.id,
            )
            .count()
        )
    else:
        ahead = (
            svc.query(SignupWaitlist)
            .filter(SignupWaitlist.left_at.is_(None))
            .count()
        )

    if seats + ahead < cap:
        # A seat is genuinely theirs: nobody waiting ahead is blocked by
        # them taking it (for a newcomer everyone waiting still fits
        # after; for the first in line, ahead is 0 by definition).
        if row is not None:
            svc.delete(row)
            svc.flush()
        return _create_account(svc, user_id, email, request)

    if row is None:
        # Join the queue at the tail — everyone still waiting is ahead.
        svc.add(SignupWaitlist(supabase_uid=user_id))
        svc.flush()
    # An existing row keeps its place untouched (asking again never
    # moves you). Commit releases the lock with the decision durable.
    svc.commit()
    raise WaitlistedError(user_id, ahead + 1)


def _waitlist_row(svc: Session, user_id: uuid.UUID) -> SignupWaitlist | None:
    """The person's queue row as the database has it NOW.

    Read twice per admission — before the lock and under it — on one
    session, and a plain query returns the object the first read loaded:
    left_at still looked empty after an erasure committed in between.
    populate_existing refreshes it from the row."""
    return (
        svc.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == user_id)
        .populate_existing()
        .first()
    )


def take_admission_lock(svc: Session) -> None:
    """Serialize admissions: write the named system_locks row and hold
    its row lock until this transaction commits (rollback releases it
    too — nothing was written).

    Portable single-row pin — the same idea the hunt claim uses, minus
    the TTL (the lock's lifetime IS the transaction's). The INSERT makes
    the row exist (no-op when it already does); the UPDATE is what takes
    the row lock — a concurrent admission's UPDATE queues behind it on
    Postgres, and on SQLite the write lock serializes writers outright.
    Both statements run inside the caller's transaction, so the seat
    count, the queue read and the users/waitlist write all happen while
    the lock is held.

    Public because ONE other writer must queue behind admissions: the
    waitlist tombstone a waiting person's GDPR erasure sets
    (app.api.v1.account._leave_waitlist). Without that side taking the
    same lock, a first sign-in could slip in between the erasure's
    identity delete and its tombstone write and admit a person whose
    erasure is about to answer 200 'erased'."""
    svc.execute(
        sa_text(
            "INSERT INTO system_locks (name, locked_until, owner_token, "
            "updated_at) VALUES (:n, NULL, NULL, CURRENT_TIMESTAMP) "
            "ON CONFLICT (name) DO NOTHING"
        ),
        {"n": ADMISSION_LOCK_NAME},
    )
    svc.execute(
        sa_text(
            "UPDATE system_locks SET updated_at = CURRENT_TIMESTAMP "
            "WHERE name = :n"
        ),
        {"n": ADMISSION_LOCK_NAME},
    )


def _create_account(svc: Session, user_id: uuid.UUID, email: str, request) -> User:
    """The admitted half of first sight: mirror row + Profile row, in a
    savepoint (the mirror-race guard), plus the post-commit drip.

    Same shape the request-path version had: flush inside the savepoint
    pins INSERT order before the Profile (Postgres enforces the FK), a
    duplicate PK loses gracefully to the winner's row with NO
    side-effects, and the drip fires only for the request that actually
    created the row. Admission also clears any waitlist row the person
    held — they have a seat now. (The request-path version also kept a
    42501-refusal branch for RLS; it died with the move to the service
    session — the table owner bypasses RLS and cannot be refused a
    grant it holds.)"""
    user = User(
        id=user_id,
        email=email,
        hashed_password="supabase-auth",  # sentinel: column is NOT NULL
    )
    try:
        svc.begin_nested()
        svc.add(user)
        svc.flush()
        _ensure_profile(user, svc)
        svc.query(SignupWaitlist).filter(
            SignupWaitlist.supabase_uid == user_id
        ).delete(synchronize_session=False)
        svc.commit()
    except IntegrityError:
        # The race (duplicate PK, or an email claimed between the check
        # and the insert) — the normal case: adopt the winner's row.
        svc.rollback()  # rolls back to (and releases) the savepoint
        winner = svc.get(User, user_id)
        if winner is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        logger.info(
            "Mirror race lost for %s — adopting the winner's row", user_id
        )
        return winner
    else:
        # AFTER commit, best-effort — firing the drip pre-commit meant a
        # race loser still sent the email. Post-commit, only the request
        # that actually created the row gets here.
        logger.info("Mirror row created for Supabase user %s", user_id)
        _fire_onboarding_drip(user, request)
        return user


def _ensure_profile(user: User, svc: Session) -> None:
    """The Profile row every per-user table hangs off — inside the
    caller's savepoint, so a race loser rolls it back with the insert."""
    if not svc.query(Profile).filter(Profile.user_id == user.id).first():
        svc.add(Profile(user_id=user.id, is_active=1))


def _fire_onboarding_drip(user: User, request) -> None:
    """Resend contact + user.created event, best-effort by design: never
    fails the request it rides on."""
    # Read before the try: the failure handler must not touch the session
    # again. It names the user by id — an email address is personal data,
    # not a log value.
    user_id = user.id
    try:
        from app.services import onboarding_service

        onboarding_service.notify_signup(
            str(user.email),
            first_name=None,
            accept_language=request.headers.get("accept-language"),
        )
    except Exception:  # noqa: BLE001 — never fail a first request over email
        logger.exception("onboarding: signup notify failed for user %s", user_id)
