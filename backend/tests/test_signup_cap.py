"""Launch gate 1 of 3 (docs/marketing/launch-plan.md §0.3): a hard
signup cap with a waitlist, enforced on the server.

One contract test per acceptance item, node ids exactly
...::test_ac_1 .. test_ac_5:

  AC-1  SIGNUP_CAP limits seats, enforced where the users row is first
        created; over the cap a person joins the queue and every
        signed-in route answers the waitlisted 403.
  AC-2  The signup_waitlist table: order of arrival, positions, admission
        of the first in line, seats freed by cap raise / account delete.
  AC-3  The cap holds under simultaneous requests (the admission lock).
  AC-4  The database itself gives no way round the cap (service-session
        sign-in, RLS lists, revoked INSERT/UPDATE on users).
  AC-5  A waiting person can delete their account (left_at tombstone),
        including the self-race: an admission that lands inside the
        erasure's identity-delete window is erased too.
"""

import threading
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlalchemy.exc import DBAPIError

from app.core.database import SessionLocal, engine
from app.main import app
from app.models import Profile, User


@pytest.fixture(scope="module")
def client():
    """TestClient with the production boot path (lifespan -> init_db ->
    alembic head), same shape as test_multiuser's client fixture."""
    with TestClient(app) as c:
        yield c
    engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _warm_auth_keypair():
    """Generate the fixture signing keypair BEFORE any thread races on
    it: auth_helpers._ensure_fixture() is lazily initialised, and the
    concurrency test mints tokens on six threads at once — without a
    warm-up each thread would generate its OWN keypair and the losers'
    tokens fail verification as 401s (an artefact of the helper, not of
    the gate under test)."""
    from tests.auth_helpers import mint_token

    mint_token(uuid.uuid4(), "keypair-warmup@test.example")


@pytest.fixture()
def db():
    """SERVICE session (SessionLocal) — the documented seeding/inspection
    path; RLS-blind on Postgres, so counting seats here is honest."""
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture(autouse=True)
def _clean_waitlist(db):
    """The waitlist starts empty for every test: positions are asserted
    absolutely (1-based among people still waiting), so leftover rows
    from a previous test in this module would shift them."""
    try:
        from app.models import SignupWaitlist
    except ImportError:  # red-first on a tree without the feature
        yield
        return
    db.query(SignupWaitlist).delete()
    db.commit()
    yield


@pytest.fixture()
def drip(monkeypatch):
    """Count onboarding emails the way test_multiuser's TestMirrorRace
    does: the Resend wire (httpx.post) is the boundary. One onboarding
    email = contact create + user.created event = 2 posts."""
    from app.core import config as cfg

    calls = []
    monkeypatch.setattr(cfg.settings, "ONBOARDING_EMAILS_ENABLED", True)
    monkeypatch.setattr(cfg.settings, "RESEND_API_KEY", "re_test_key")

    def fake_post(url, *args, **kwargs):
        calls.append(url)
        return type("R", (), {"status_code": 201, "text": ""})()

    monkeypatch.setattr(httpx, "post", fake_post)
    return calls


def _set_cap(monkeypatch, value) -> None:
    from app.core import config as cfg

    monkeypatch.setattr(cfg.settings, "SIGNUP_CAP", value)


def _seats(db) -> int:
    """A seat is a users row with is_active true."""
    return (
        db.query(func.count())
        .select_from(User)
        .filter(User.is_active.is_(True))
        .scalar()
    )


def _waiting(db) -> int:
    from app.models import SignupWaitlist

    return (
        db.query(func.count())
        .select_from(SignupWaitlist)
        .filter(SignupWaitlist.left_at.is_(None))
        .scalar()
    )


def _hit(client, uid: uuid.UUID, email: str, path: str = "/api/v1/profile/me"):
    """One signed-in request as (uid, email) — no mirror row is created
    by the test itself, so the request IS the first sight."""
    from tests.auth_helpers import mint_token

    return client.get(
        path, headers={"Authorization": f"Bearer {mint_token(uid, email)}"}
    )


def _unique_email(tag: str) -> str:
    return f"{tag}-{uuid.uuid4().hex[:8]}@test.example"


def test_ac_1(client, db, monkeypatch, drip):
    """A new setting SIGNUP_CAP limits how many people hold a seat,
    enforced where the account row is first created."""
    from app.core.config import Settings

    # The setting: optional integer >= 0 (negative refuses to start);
    # unset means 50 with DEBUG false and no cap with DEBUG true, so
    # existing tests need no change; 0 is a real cap, never 'no cap'.
    assert Settings(DEBUG=True).signup_cap() is None
    assert Settings(
        DEBUG=False,
        SUPABASE_URL="https://cap-check.supabase.co",
        DATABASE_URL="postgresql://u:p@h:5432/db",
        CORS_ORIGINS="https://cap-check.example",
    ).signup_cap() == 50
    assert Settings(DEBUG=True, SIGNUP_CAP=0).signup_cap() == 0
    with pytest.raises(Exception, match="SIGNUP_CAP"):
        Settings(DEBUG=True, SIGNUP_CAP=-1)

    # --- enforcement, with exactly one seat free and nobody waiting ---
    seats_before = _seats(db)
    assert _waiting(db) == 0
    _set_cap(monkeypatch, seats_before + 1)

    uid_a, email_a = uuid.uuid4(), _unique_email("cap-a")
    r = _hit(client, uid_a, email_a)
    assert r.status_code == 200, r.text
    user_a = db.get(User, uid_a)
    assert user_a is not None and user_a.is_active, "admitted: users row"
    assert (
        db.query(Profile).filter(Profile.user_id == uid_a).count() == 1
    ), "admitted: Profile row"
    assert len(drip) == 2, "admitted: one onboarding email (contact + event)"

    # --- the next newcomer is over the cap: waitlisted, nothing created ---
    uid_b = uuid.uuid4()
    r = _hit(client, uid_b, _unique_email("cap-b"))
    assert r.status_code == 403, f"over the cap answered {r.status_code}: {r.text}"
    body = r.json()
    assert body["code"] == "waitlisted"
    assert body["position"] == 1
    assert "1" in body["detail"], (
        f"the detail must contain the position in a readable sentence, got {body['detail']!r}"
    )
    assert db.get(User, uid_b) is None, "waitlisted: no users row"
    assert (
        db.query(Profile).filter(Profile.user_id == uid_b).count() == 0
    ), "waitlisted: no Profile row"
    assert len(drip) == 2, "waitlisted: no onboarding email"

    # Every OTHER signed-in route answers the same 403 for this person.
    r = _hit(client, uid_b, _unique_email("cap-b"), path="/api/v1/pipeline/status")
    assert r.status_code == 403 and r.json()["code"] == "waitlisted"

    # --- a person who already has an active users row is never refused,
    # even with the cap at 0 (below the number of accounts) ---
    _set_cap(monkeypatch, 0)
    r = _hit(client, uid_a, email_a)
    assert r.status_code == 200, (
        f"an existing seat-holder was refused at cap 0: {r.status_code} {r.text}"
    )

    # --- today's refusals stay ---
    # A new identity whose email already belongs to another users row: 401.
    r = _hit(client, uuid.uuid4(), email_a)
    assert r.status_code == 401, (
        f"a new identity reusing {email_a} must get 401, got {r.status_code}"
    )
    # A deactivated user: 401.
    user_a.is_active = False
    db.commit()
    r = _hit(client, uid_a, email_a)
    assert r.status_code == 401


def test_ac_2(client, db, monkeypatch, drip, tmp_path):
    """People over the cap wait in signup_waitlist, in order of arrival;
    a free seat belongs to the first in line, whoever asks first."""
    from pathlib import Path

    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory
    from sqlalchemy import Integer, Uuid, create_engine
    from sqlalchemy import inspect as sa_inspect

    from alembic import command
    from app.models import SignupWaitlist

    # --- the migration: one new *_signup_waitlist* file, revising the
    # single previous head, and its downgrade removes the table ---
    backend_dir = Path(__file__).resolve().parent.parent
    versions = backend_dir / "alembic" / "versions"
    files = sorted(p.name for p in versions.glob("*_signup_waitlist*.py"))
    assert files, "no migration file name contains '_signup_waitlist'"
    script = ScriptDirectory.from_config(
        AlembicConfig(str(backend_dir / "alembic.ini"))
    )
    heads = script.get_heads()
    assert len(heads) == 1, f"the alembic graph forked: {heads}"
    head = script.get_revision(heads[0])
    assert head.path and "_signup_waitlist" in Path(head.path).name, (
        "the waitlist migration must be the head of the chain"
    )
    # 'revises the current single head': the parent is a real revision
    # of the pre-existing chain (not a merge, not a fork).
    assert script.get_revision(head.down_revision) is not None

    url = f"sqlite:///{tmp_path / 'gate_migration.db'}"
    cfg = AlembicConfig(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    scratch = create_engine(url)
    try:
        assert "signup_waitlist" in sa_inspect(scratch).get_table_names()
        command.downgrade(cfg, "-1")
        assert "signup_waitlist" not in sa_inspect(scratch).get_table_names()
    finally:
        scratch.dispose()

    # --- the table shape: arrival order, uid-only, no email or name ---
    cols = SignupWaitlist.__table__.c
    assert set(cols.keys()) == {"id", "supabase_uid", "joined_at", "left_at"}, (
        "the waitlist holds no email address and no name — a waiting "
        f"person has no account; got columns {sorted(cols.keys())}"
    )
    assert cols["id"].primary_key and isinstance(cols["id"].type, Integer)
    assert isinstance(cols["supabase_uid"].type, Uuid), (
        "supabase_uid must be a Uuid column — it keys the future users row"
    )
    assert not cols["supabase_uid"].nullable and cols["supabase_uid"].unique
    assert not cols["joined_at"].nullable
    assert cols["left_at"].nullable
    assert "user_id" not in cols, (
        "a user_id column would put the table in the RLS own_rows list "
        "(test_units) and make it readable by request sessions"
    )

    # --- three people wait, in order of arrival, positions 1..3 ---
    seats = _seats(db)
    _set_cap(monkeypatch, seats)  # full: no seat for anybody new
    waiters = [(uuid.uuid4(), _unique_email("w")) for _ in range(3)]
    for n, (uid, email) in enumerate(waiters, start=1):
        r = _hit(client, uid, email)
        assert r.status_code == 403, r.text
        assert r.json()["position"] == n

    rows = db.query(SignupWaitlist).order_by(SignupWaitlist.id).all()
    assert [r.supabase_uid for r in rows] == [uid for uid, _ in waiters]
    assert all(r.joined_at is not None for r in rows)
    assert all(r.left_at is None for r in rows)

    # Asking again keeps the place.
    r = _hit(client, *waiters[0])
    assert r.status_code == 403 and r.json()["position"] == 1
    assert _waiting(db) == 3, "asking again must not add a place"

    # --- one free seat (cap raised — that is how seats free up): the
    # newcomer gets position 4, the second in line stays second, and the
    # first in line is the one admitted ---
    _set_cap(monkeypatch, seats + 1)
    newcomer = (uuid.uuid4(), _unique_email("newcomer"))
    r = _hit(client, *newcomer)
    assert r.status_code == 403 and r.json()["position"] == 4, (
        "a free seat with people waiting belongs to the first in line — "
        f"a newcomer must get position 4, got {r.json().get('position')}"
    )
    r = _hit(client, *waiters[1])
    assert r.status_code == 403 and r.json()["position"] == 2, (
        "the second in line stays second while the first has not returned"
    )

    first_uid, first_email = waiters[0]
    r = _hit(client, first_uid, first_email)
    assert r.status_code == 200, r.text
    assert db.get(User, first_uid) is not None, "admitted from the queue"
    assert (
        db.query(Profile).filter(Profile.user_id == first_uid).count() == 1
    ), "admission runs the first-sign-in side effects"
    assert (
        db.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == first_uid)
        .count()
        == 0
    ), "admission deletes the waitlist row"
    assert len(drip) == 2, "exactly one onboarding email on admission"

    # Everyone behind moved up one; the newcomer is still behind them all.
    for (uid, email), position in zip(waiters[1:] + [newcomer], [1, 2, 3]):
        r = _hit(client, uid, email)
        assert r.status_code == 403 and r.json()["position"] == position

    # --- seats free up when an account is deleted ---
    from tests.auth_helpers import mint_token

    token = mint_token(first_uid, first_email)
    r = client.delete(
        "/api/v1/account/delete", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200 and r.json()["status"] == "erased", r.text
    assert _seats(db) == seats, "a deleted account frees its seat"

    second_uid, second_email = waiters[1]
    r = _hit(client, second_uid, second_email)
    assert r.status_code == 200, (
        "the new first in line must take the seat the deletion freed: "
        f"{r.status_code} {r.text[:200]}"
    )
    assert (
        db.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == second_uid)
        .count()
        == 0
    )


def test_ac_3(client, db, monkeypatch, drip):
    """The cap holds under simultaneous requests: one admission
    transaction at a time, on real threads. (The pre-existing
    TestMirrorRace tests in tests/test_multiuser.py pin the uncapped
    burst separately and run unchanged.)"""
    from tests.auth_helpers import mint_token

    def _clear_queue():
        from app.models import SignupWaitlist

        db.query(SignupWaitlist).delete()
        db.commit()

    def _burst(people, path="/api/v1/profile/me"):
        """Release everyone at the same moment on real threads."""
        results = []
        guard = threading.Lock()

        def go(uid: uuid.UUID, email: str) -> None:
            token = mint_token(uid, email)
            resp = client.get(
                path, headers={"Authorization": f"Bearer {token}"}
            )
            with guard:
                results.append(resp)

        threads = [
            threading.Thread(target=go, args=person) for person in people
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    # 6 new people at the same moment with 1 seat free, 5 times over.
    for round_no in range(5):
        _clear_queue()
        cap = _seats(db) + 1  # exactly one seat free
        _set_cap(monkeypatch, cap)
        users_before = db.query(User).count()
        drip_before = len(drip)

        people = [
            (uuid.uuid4(), _unique_email(f"race{round_no}")) for _ in range(6)
        ]
        results = _burst(people)

        statuses = sorted(r.status_code for r in results)
        assert all(s in (200, 403) for s in statuses), (
            f"round {round_no}: a request answered outside 200/403 — "
            f"{statuses} (a 500 means the admission race is live)"
        )
        assert statuses.count(200) == 1, (
            f"round {round_no}: {statuses.count(200)} of 6 admitted with "
            "one seat free — the cap does not hold under simultaneity"
        )
        positions = sorted(
            r.json()["position"] for r in results if r.status_code == 403
        )
        assert positions == [1, 2, 3, 4, 5], (
            f"round {round_no}: the five refused must hold positions "
            f"1..5 with none repeated, got {positions}"
        )
        assert db.query(User).count() == users_before + 1, (
            f"round {round_no}: exactly one users row may appear"
        )
        assert len(drip) == drip_before + 2, (
            f"round {round_no}: exactly one onboarding email "
            f"(contact + event), got {len(drip) - drip_before} Resend calls"
        )
        assert _seats(db) == cap, "the admitted person took the free seat"

    # Three simultaneous FIRST requests of one new person: one waitlist
    # row, all reporting the same position.
    _clear_queue()
    _set_cap(monkeypatch, _seats(db))  # full — no seat
    from app.models import SignupWaitlist

    same_person = (uuid.uuid4(), _unique_email("same-person"))
    results = _burst([same_person] * 3)
    assert all(r.status_code == 403 for r in results), (
        [r.status_code for r in results],
    )
    assert all(r.json()["position"] == 1 for r in results), (
        [r.json()["position"] for r in results],
        "concurrent first requests of one person must report one position",
    )
    rows = (
        db.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == same_person[0])
        .all()
    )
    assert len(rows) == 1, (
        f"{len(rows)} waitlist rows for one person — the burst must "
        "queue them once, not once per request"
    )


def test_ac_4(client, db):
    """The database itself gives no way round the cap: the waitlist is a
    locked service table, and the authenticated role can no longer write
    the users table through Supabase's Data API."""
    from app.core import rls_sql

    # (2) signup_waitlist is in LOCKED_SERVICE_TABLES and in no other
    # list there — checked on every backend (pure Python lists).
    assert "signup_waitlist" in rls_sql.LOCKED_SERVICE_TABLES, (
        "signup_waitlist must be a locked service table: the queue is "
        "not readable through the Data API and only the admission gate "
        "(service session) writes it"
    )
    for name in ("USER_TABLES", "ALL_RLS_TABLES", "SHARED_READ_TABLES"):
        listing = getattr(rls_sql, name)
        assert "signup_waitlist" not in listing, (
            f"signup_waitlist is listed in rls_sql.{name} — that grants "
            "request sessions Data-API access the waitlist must not have"
        )

    # (1)+(3) are Postgres facts: SQLite has no roles and no RLS (the
    # migration and the listener no-op there), so the suite's SQLite leg
    # checks the lists above and CI's Postgres leg checks the wire.
    if engine.dialect.name != "postgresql":
        return

    from sqlalchemy import text

    from app.core.database import RequestSessionLocal
    from app.core.rls_sql import ensure_rls

    # The "existing person": a seat-holder with their own row (seeded on
    # the SERVICE session — the documented seeding path).
    existing_uid = uuid.uuid4()
    db.add(
        User(
            id=existing_uid,
            email=_unique_email("ac4-holder"),
            hashed_password="supabase-auth",
        )
    )
    db.commit()
    new_uid = uuid.uuid4()

    # Production carries both grants today — grant them first, or the
    # revoke below has nothing to remove and this test proves nothing.
    with engine.begin() as conn:
        conn.execute(text("GRANT INSERT, UPDATE ON users TO authenticated"))
    with engine.begin() as conn:
        ensure_rls(conn)

    # INSERT on users as a new person: the Data-API road round the cap.
    with RequestSessionLocal() as session:
        session.info["rls_sub"] = new_uid
        with pytest.raises(DBAPIError, match="permission denied"):
            session.execute(
                text(
                    "INSERT INTO users (id, email, hashed_password, "
                    "is_active, is_superuser, is_verified, created_at) "
                    "VALUES (:i, :e, 'supabase-auth', true, false, "
                    "false, CURRENT_TIMESTAMP)"
                ),
                {"i": new_uid, "e": _unique_email("ac4-intruder")},
            )
            session.commit()

    # UPDATE of is_active on their own row as an existing person: the
    # "switch your seat off, let an accomplice in, switch it back" road.
    with RequestSessionLocal() as session:
        session.info["rls_sub"] = existing_uid
        with pytest.raises(DBAPIError, match="permission denied"):
            session.execute(
                text("UPDATE users SET is_active = false WHERE id = :u"),
                {"u": existing_uid},
            )
            session.commit()

    # signup_waitlist: a request session reads 0 rows even though a row
    # EXISTS — seeded on the service session, the honest path (SELECT is
    # granted schema-wide but RLS has no policy: deny-all; an empty table
    # could not tell deny-all from a fail-open policy) — and cannot
    # write at all.
    from app.models import SignupWaitlist

    db.add(SignupWaitlist(supabase_uid=uuid.uuid4()))
    db.commit()
    with RequestSessionLocal() as session:
        session.info["rls_sub"] = existing_uid
        assert (
            session.execute(text("SELECT count(*) FROM signup_waitlist")).scalar()
            == 0
        ), "the queue must be invisible to request sessions"
        # One transaction per probe: on Postgres a permission denial
        # aborts the session's transaction, so without the rollback the
        # NEXT probe would fail with InFailedSqlTransaction ("current
        # transaction is aborted") instead of reporting its own
        # permission denied — and prove nothing about grants.
        session.rollback()
        for stmt in (
            "INSERT INTO signup_waitlist (supabase_uid, joined_at) "
            "VALUES (:u, CURRENT_TIMESTAMP)",
            "UPDATE signup_waitlist SET left_at = CURRENT_TIMESTAMP",
            "DELETE FROM signup_waitlist",
        ):
            with pytest.raises(DBAPIError, match="permission denied"):
                session.execute(
                    text(stmt), {"u": new_uid} if ":u" in stmt else {}
                )
                session.commit()
            session.rollback()


def _bearer(uid: uuid.UUID, email: str) -> dict:
    from tests.auth_helpers import mint_token

    return {"Authorization": f"Bearer {mint_token(uid, email)}"}


def test_ac_5(client, db, monkeypatch):
    """A waiting person can delete their account: identity first (503
    keeps the place on failure), then left_at — after which their
    still-valid token meets 401 everywhere, this route included."""
    from app.models import SignupWaitlist
    from tests.auth_helpers import stub_supabase_delete

    def _row(uid):
        return (
            db.query(SignupWaitlist)
            .filter(SignupWaitlist.supabase_uid == uid)
            .one()
        )

    seats = _seats(db)
    _set_cap(monkeypatch, seats)  # full: everyone new waits
    w1 = (uuid.uuid4(), _unique_email("leave1"))
    w2 = (uuid.uuid4(), _unique_email("leave2"))
    r = _hit(client, *w1)
    assert r.status_code == 403 and r.json()["position"] == 1
    r = _hit(client, *w2)
    assert r.status_code == 403 and r.json()["position"] == 2

    # The Supabase identity dies first; its failure changes nothing and
    # keeps the place.
    stub_supabase_delete(monkeypatch, result=False)
    r = client.delete("/api/v1/account/delete", headers=_bearer(*w1))
    assert r.status_code == 503, (
        f"identity erasure failure must 503 with nothing changed, got "
        f"{r.status_code}: {r.text[:200]}"
    )
    assert _row(w1[0]).left_at is None, "a failed erasure keeps the place"
    r = _hit(client, *w2)
    assert r.status_code == 403 and r.json()["position"] == 2, (
        "a failed erasure must not move anyone"
    )

    # Success: 200 'erased', left_at set, everyone behind moves up one.
    stub_supabase_delete(monkeypatch, result=True)
    r = client.delete("/api/v1/account/delete", headers=_bearer(*w1))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "erased"
    assert _row(w1[0]).left_at is not None
    r = _hit(client, *w2)
    assert r.status_code == 403 and r.json()["position"] == 1

    # While left_at is set, every signed-in request of theirs — this
    # route included — gets 401 and creates nothing, even with free seats.
    _set_cap(monkeypatch, seats + 5)
    r = _hit(client, *w1)
    assert r.status_code == 401, (
        f"a deleted waiting person must meet 401, not {r.status_code}"
    )
    r = client.delete("/api/v1/account/delete", headers=_bearer(*w1))
    assert r.status_code == 401
    assert db.get(User, w1[0]) is None, "no users row may appear"
    assert (
        db.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == w1[0])
        .count()
        == 1
    ), "no new place in line may appear (the old row stays tombstoned)"
    r = _hit(client, *w2)
    assert r.status_code == 200, (
        "with free seats the next in line gets in: "
        f"{r.status_code} {r.text[:200]}"
    )

    # Account deletion for people who HAVE a users row is unchanged:
    # 200 'erased', tombstone (redacted email, display_name null,
    # is_active false), and 401 on the token's remaining validity.
    holder_uid, holder_email = w2
    r = client.delete(
        "/api/v1/account/delete", headers=_bearer(holder_uid, holder_email)
    )
    assert r.status_code == 200 and r.json()["status"] == "erased", r.text
    holder = db.get(User, holder_uid)
    assert holder is not None and not holder.is_active
    assert holder.email.startswith("erased-") and holder.display_name is None
    r = _hit(client, holder_uid, holder_email)
    assert r.status_code == 401


def test_ac_5_race_admission_during_erasure(client, db, monkeypatch):
    """AC-5's self-race: the person fires DELETE /api/v1/account/delete
    and, while the route is still inside its Supabase identity-erase
    call, a seat opens and their OTHER signed-in request arrives and
    completes.

    At that moment the other request is legitimately served — the seat
    is free and nobody is ahead of them — but the erasure that is about
    to answer 'erased' must not leave the account that just appeared
    alive: the route's local half has to run the seat-holder's erasure
    over it too (tombstone, real email redacted), not just look for a
    waitlist row that no longer exists. Otherwise personal data (a live
    users row carrying the real email address) survives a completed
    GDPR erasure, a seat is consumed forever by an account nobody can
    ever sign into, and the still-valid token keeps full service for
    up to an hour after 'erased'.

    Orchestration: the other request runs INSIDE the (stubbed)
    identity-erase call, on a plain TestClient — not the module's
    lifespan client, whose single portal this route is blocking, but
    one that spins a fresh event loop per request, i.e. exactly a
    second browser tab while the first is mid-flight."""
    from fastapi.testclient import TestClient

    from app.main import app as _app
    from app.services import supabase_admin
    from tests.auth_helpers import mint_token

    seats = _seats(db)
    _set_cap(monkeypatch, seats)  # full: the person joins the queue
    w = (uuid.uuid4(), _unique_email("race-erase"))
    r = _hit(client, *w)
    assert r.status_code == 403 and r.json()["position"] == 1

    mid_flight = {}

    def _delete_user_while_a_seat_opens(uid: str) -> bool:
        # The identity erase is "in flight" while a seat opens and the
        # person's other request completes — deterministic: this stub
        # only returns once that request is fully served.
        _set_cap(monkeypatch, seats + 1)
        other = TestClient(_app)  # fresh portal per request — see docstring
        try:
            mid_flight["resp"] = other.get(
                "/api/v1/profile/me",
                headers={"Authorization": f"Bearer {mint_token(*w)}"},
            )
        finally:
            other.close()
        return True

    monkeypatch.setattr(supabase_admin, "delete_user", _delete_user_while_a_seat_opens)
    r = client.delete("/api/v1/account/delete", headers=_bearer(*w))
    assert r.status_code == 200 and r.json()["status"] == "erased", r.text

    # The concurrent request completed inside the erase call and was
    # served as a first sign-in (the seat was genuinely theirs at that
    # moment — the race is not that they were served, but what the
    # erasure does about it).
    assert mid_flight["resp"].status_code == 200, mid_flight["resp"].text[:200]

    # The erasure completed over the account that appeared: tombstoned,
    # real email redacted, its Profile row gone — no live row survives
    # a 200 'erased'.
    holder = db.get(User, w[0])
    assert holder is not None and not holder.is_active, (
        "a users row admitted mid-erasure must end tombstoned, not live "
        "with the person's real email"
    )
    assert holder.email.startswith("erased-") and holder.display_name is None
    assert (
        db.query(Profile).filter(Profile.user_id == w[0]).count() == 0
    ), "the mid-erasure admission's Profile row dies with the account"

    # And the still-valid token meets 401 everywhere afterwards.
    r = _hit(client, *w)
    assert r.status_code == 401, (
        f"post-erasure request answered {r.status_code}: the ghost row "
        "would keep serving a deleted identity"
    )
