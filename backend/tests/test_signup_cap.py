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

import logging
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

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


# What the app page asks for the moment it opens (src/app/app/page.tsx):
# one person landing is three signed-in requests at once.
_APP_PAGE_PATHS = (
    "/api/v1/profile/me",
    "/api/v1/profile/status",
    "/api/v1/pipeline/status",
)
_DELETE_PATH = "/api/v1/account/delete"

# A burst still running this long is not slow, it is stalled: the fault
# the burst tests pin is the pool's 30 s checkout timeout (QueuePool
# gives 5 + 10 connections), and the limit sits under it.
_BURST_LIMIT_SECONDS = 20


def _release(client, calls, limit=_BURST_LIMIT_SECONDS):
    """Start every call at the same moment, each on its own thread, and
    return one (status, body, seconds) per call, in the order given. A
    call the app raised on comes back as ("EXC", repr of the exception):
    the module client re-raises server errors instead of answering 500.

    Bounded — a call still running at `limit` fails the test, and the
    stragglers are then waited out (they end at the pool timeout), so a
    stalled burst does not leak into the next test."""
    out = [None] * len(calls)
    gate = threading.Barrier(len(calls))

    def go(i, method, path, headers):
        gate.wait(10)
        began = time.monotonic()
        try:
            resp = getattr(client, method)(path, headers=headers)
            answer = (resp.status_code, resp.json())
        except Exception as exc:  # noqa: BLE001 — the caller asserts on it
            answer = ("EXC", repr(exc))
        out[i] = (*answer, round(time.monotonic() - began, 1))

    threads = [
        threading.Thread(target=go, args=(i, *call)) for i, call in enumerate(calls)
    ]
    for t in threads:
        t.start()
    deadline = time.monotonic() + limit
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    stalled = [
        f"{method} {path}"
        for (method, path, _), answer in zip(calls, out)
        if answer is None
    ]
    for t in threads:
        t.join(45)
    assert not stalled, (
        f"{len(stalled)} of {len(calls)} calls were still running after "
        f"{limit} s — stalled, not slow ({stalled[:3]}); the calls that "
        f"did answer: {_tally([a for a in out if a])}"
    )
    return out


def _tally(out) -> str:
    """What a burst answered: codes with counts, the slowest call, and the
    first exceptions — the assertion message of the burst tests."""
    codes = Counter(str(code) for code, _, _ in out)
    raised = [body for code, body, _ in out if code == "EXC"][:2]
    slowest = max((seconds for _, _, seconds in out), default=0)
    return f"{dict(codes)}, slowest {slowest} s, raised {raised}"


def _first_wave(people):
    """Three requests per person, all at once — the app page's first wave."""
    return [
        ("get", path, _bearer(*person))
        for person in people
        for path in _APP_PAGE_PATHS
    ]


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


def test_ac_1_signup_failure_log_holds_no_address(client, db, monkeypatch, caplog):
    """The onboarding email is best-effort: when it fails the person is
    still admitted, and the failure is logged — by user id, never by the
    email address (the log is not a place to keep one)."""
    from app.services import onboarding_service

    def mail_provider_down(*args, **kwargs):
        raise RuntimeError("mail provider down")

    monkeypatch.setattr(onboarding_service, "notify_signup", mail_provider_down)
    uid, email = uuid.uuid4(), _unique_email("unlogged")

    with caplog.at_level(logging.INFO):
        r = _hit(client, uid, email)
    assert r.status_code == 200, r.text
    assert db.get(User, uid) is not None, "a failed email must not cost the seat"

    logged = [rec.getMessage() for rec in caplog.records]
    failures = [m for m in logged if "signup notify failed" in m]
    assert len(failures) == 1, f"the failed email is logged exactly once: {logged}"
    assert str(uid) in failures[0], "the failure names the user, by id"
    assert not any(email in m for m in logged), (
        f"the person's email address is in the log: {logged}"
    )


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

    # --- the migration: one new *_signup_waitlist* file, on the head's
    # lineage, revising a real revision of the chain, and its downgrade
    # removes the table ---
    backend_dir = Path(__file__).resolve().parent.parent
    versions = backend_dir / "alembic" / "versions"
    files = sorted(p.name for p in versions.glob("*_signup_waitlist*.py"))
    assert files, "no migration file name contains '_signup_waitlist'"
    script = ScriptDirectory.from_config(
        AlembicConfig(str(backend_dir / "alembic.ini"))
    )
    heads = script.get_heads()
    assert len(heads) == 1, f"the alembic graph forked: {heads}"
    # Found by FILE NAME among the HEAD's ancestors — not "it is the
    # head": the next migration anyone stacks on top must not turn this
    # red (test_reg3_manual_job_creator.test_ac_1: the trap).
    lineage = list(script.iterate_revisions(heads[0], "base"))
    waitlist = [rev for rev in lineage if "_signup_waitlist" in Path(rev.path).name]
    assert len(waitlist) == 1, (
        f"expected exactly one migration file named *_signup_waitlist* on the "
        f"head's lineage, found {[Path(rev.path).name for rev in waitlist]}"
    )
    waitlist = waitlist[0]
    # 'revises the current single head': the parent is a real revision
    # of the pre-existing chain (not a merge, not a fork).
    assert script.get_revision(waitlist.down_revision) is not None
    # Downgrade to ITS OWN down_revision, never a relative '-1': with a
    # later migration stacked on top, '-1' pops that one instead and
    # leaves the table here.
    target = waitlist.down_revision
    assert isinstance(target, str) and target, (
        "the waitlist migration has no down_revision to downgrade to"
    )

    url = f"sqlite:///{tmp_path / 'gate_migration.db'}"
    cfg = AlembicConfig(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    scratch = create_engine(url)
    try:
        assert "signup_waitlist" in sa_inspect(scratch).get_table_names()
        command.downgrade(cfg, target)
        assert "signup_waitlist" not in sa_inspect(scratch).get_table_names(), (
            "the downgrade to its own down_revision left signup_waitlist behind"
        )
    finally:
        scratch.dispose()
    assert len(script.get_heads()) == 1, "still exactly one head after all of that"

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


def _landing(n: int):
    """n people who have never been seen, each about to open the app page."""
    return [(uuid.uuid4(), _unique_email("landing")) for _ in range(n)]


def _places_per_person(out, people):
    """The place each person's three answers report — they must agree."""
    places = []
    for n in range(len(people)):
        answers = {body["position"] for _, body, _ in out[n * 3 : n * 3 + 3]}
        assert len(answers) == 1, (
            f"person {n + 1}'s three answers disagree: {sorted(answers)}"
        )
        places.append(answers.pop())
    return places


def test_ac_3_burst_full_cap(client, db, monkeypatch):
    """No request answers 500 because others arrive at the same time.

    24 people open the app page at once on a full beta: 72 first-sight
    requests. Every one is the waitlisted 403, each person's three
    answers agree, and the 24 places are 1..24 with none repeated.

    (At 2cdb7c4 on Postgres: the request session kept its pooled
    connection after its lookup missed, and the gate opened a second
    session on the same pool — from 15 requests at once each held one
    connection and waited 30 s for another: 500.)"""
    _set_cap(monkeypatch, _seats(db))  # full

    people = _landing(24)
    out = _release(client, _first_wave(people))
    assert all(code == 403 for code, _, _ in out), (
        f"a landing on a full beta answered something other than 403: {_tally(out)}"
    )
    assert sorted(_places_per_person(out, people)) == list(range(1, 25)), (
        "24 people must hold places 1..24 with none repeated"
    )
    assert [uid for uid, _ in people if db.get(User, uid)] == [], (
        "a person who was refused got a users row"
    )
    assert _waiting(db) == 24, "everyone landed in the queue exactly once"


def test_ac_3_burst_three_seats_free(client, db, monkeypatch, drip):
    """Same landing with three seats free: exactly three people are
    admitted (each with a Profile row and ONE onboarding email), the
    other 21 hold places 1..21, and nobody is answered 500."""
    cap = _seats(db) + 3
    _set_cap(monkeypatch, cap)

    people = _landing(24)
    out = _release(client, _first_wave(people))
    assert {code for code, _, _ in out} <= {200, 403}, (
        f"the burst answered outside 200/403: {_tally(out)}"
    )

    admitted = [n for n in range(len(people)) if out[n * 3][0] == 200]
    assert len(admitted) == 3, (
        f"{len(admitted)} of 24 admitted with three seats free — the cap "
        f"does not hold under simultaneity: {_tally(out)}"
    )
    refused = [n for n in range(len(people)) if n not in admitted]
    for n in admitted:
        assert [out[n * 3 + k][0] for k in range(3)] == [200, 200, 200], (
            f"an admitted person's three answers disagree: {out[n * 3 : n * 3 + 3]}"
        )
    places = [out[n * 3][1]["position"] for n in refused]
    assert sorted(places) == list(range(1, 22)), (
        f"the 21 refused must hold places 1..21 with none repeated, got {sorted(places)}"
    )

    assert _seats(db) == cap, "exactly the three free seats are taken"
    uids = [people[n][0] for n in admitted]
    assert (
        db.query(Profile).filter(Profile.user_id.in_(uids)).count() == 3
    ), "admission runs the first-sign-in side effects once per person"
    assert len(drip) == 6, (
        f"exactly three onboarding emails (contact + event each), got "
        f"{len(drip)} Resend calls"
    )


def _erasure(person) -> tuple:
    """A DELETE of this person's own account — the real route, real token."""
    return ("delete", _DELETE_PATH, _bearer(*person))


def test_ac_3_burst_mixed(client, db, monkeypatch, drip):
    """One burst of everything the gate handles at once: four people
    already waiting, eight newcomers, three seat holders, a waiting
    person's erasure and a seat holder's — which opens a seat in the
    middle of the burst.

    The three goals, on real threads: the cap holds (the seat that
    opened goes to the first in line or nobody), no request answers 500,
    and two erasures answered 200 leave nothing live behind."""
    cap = _seats(db) + 3
    _set_cap(monkeypatch, cap)
    staying = _landing(2)
    leaving_holder = (uuid.uuid4(), _unique_email("holder-leaving"))
    for person in (*staying, leaving_holder):
        assert _hit(client, *person).status_code == 200, "three seat holders"
    # Full again: five people join the queue, the first of them first in line.
    first = (uuid.uuid4(), _unique_email("first-in-line"))
    behind = _landing(4)
    for n, person in enumerate((first, *behind), start=1):
        r = _hit(client, *person)
        assert r.status_code == 403 and r.json()["position"] == n
    newcomers = _landing(8)
    leaver = (uuid.uuid4(), _unique_email("leaver"))
    drip_before = len(drip)  # the three holders above each sent one

    out = _release(
        client,
        _first_wave((first, *behind))
        + _first_wave(newcomers)
        + _first_wave((*staying, leaving_holder))
        + [_erasure(leaver), _erasure(leaving_holder)],
    )
    assert {code for code, _, _ in out} <= {200, 401, 403, 404}, (
        f"the burst answered outside 200/401/403/404: {_tally(out)}"
    )
    queue_out = out[:15]
    newcomer_out = out[15:39]
    holder_out = out[39:48]
    erase_out = out[48:]

    # The two holders who stay are served, whatever else is in flight.
    assert all(code == 200 for code, _, _ in holder_out[:6]), _tally(holder_out)
    # The holder being erased may meet their own erasure mid-flight:
    # 401 (tombstoned) or 404 (the Profile went between auth and handler).
    assert all(code in (200, 401, 404) for code, _, _ in holder_out[6:]), _tally(
        holder_out
    )
    assert all(code == 200 and body["status"] == "erased" for code, body, _ in erase_out), (
        _tally(erase_out)
    )
    # The seat that opened is the first in line's, or nobody's. Each of
    # their answers is true at its own moment: 200, or 403 at place 1
    # from before the seat opened.
    for code, body, _ in queue_out[:3]:
        assert code == 200 or (code == 403 and body["position"] == 1), queue_out[:3]
    admitted = 1 if any(code == 200 for code, _, _ in queue_out[:3]) else 0
    assert all(code == 403 for code, _, _ in queue_out[3:] + newcomer_out), (
        f"someone other than the first in line was admitted: {_tally(out)}"
    )
    assert len(drip) - drip_before == 2 * admitted, (
        f"{len(drip) - drip_before} Resend calls for {admitted} admission(s) in the burst"
    )
    assert _seats(db) == cap - 1 + admitted, "the cap holds"
    assert _waiting(db) == 13 - admitted, "the people still waiting"

    # Afterwards: the two erasures are true, the seat is still the first
    # in line's, and the queue is 1..n with nobody skipped.
    assert _hit(client, *leaver).status_code == 401
    assert _hit(client, *leaving_holder).status_code == 401
    assert db.get(User, leaver[0]) is None, "an erased waiting person has a users row"
    assert not db.get(User, leaving_holder[0]).is_active, "an erased holder is live"
    assert _hit(client, *first).status_code == 200, "the seat goes to the first in line"
    places = []
    for person in (*behind, *newcomers):
        r = _hit(client, *person)
        assert r.status_code == 403, f"{r.status_code} {r.text[:120]}"
        places.append(r.json()["position"])
    assert sorted(places) == list(range(1, 13)), (
        f"twelve people still waiting must hold places 1..12, got {sorted(places)}"
    )


def test_ac_3_burst_uncapped(client, db, monkeypatch, drip):
    """With no cap (SIGNUP_CAP unset in development and tests) first sight
    is what it was before the gate. The request now gives its connection
    back before the gate's session opens there too, so 20 people landing
    at once — 60 first-sight requests, each person's three racing to
    create one row — still answer 200, with one account and one
    onboarding email each."""
    _set_cap(monkeypatch, None)

    people = _landing(20)
    out = _release(client, _first_wave(people))
    assert all(code == 200 for code, _, _ in out), _tally(out)
    uids = [uid for uid, _ in people]
    assert [uid for uid in uids if db.get(User, uid) is None] == [], (
        "everyone landed an account"
    )
    assert db.query(Profile).filter(Profile.user_id.in_(uids)).count() == 20, (
        "exactly one Profile per person — the mirror race has one winner"
    )
    assert len(drip) == 40, (
        f"exactly twenty onboarding emails (contact + event each), got "
        f"{len(drip)} Resend calls"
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
    # The reply is true: the person has LEFT the queue (the row stays as
    # a tombstone, asserted below — it is not deleted) and their login
    # and personal data are.
    detail = r.json()["detail"].lower()
    assert "left the waiting list" in detail and "login" in detail, r.text
    assert "entry" not in detail, (
        f"the reply claims the waiting-list entry was deleted; it stays "
        f"(left_at set): {r.text}"
    )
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


def test_ac_5_deletion_between_first_read_and_lock(client, db, monkeypatch):
    """The erasure's local half commits AFTER the person's other request
    has read the queue (no tombstone yet) and BEFORE it takes the
    admission lock, and a seat opens. That request must see the tombstone
    on its second read — the one under the lock — answer 401, and create
    no users row.

    (At 2cdb7c4 the second read returned the object the first one had
    loaded, left_at still empty: the request took the open seat, and a
    person whose DELETE had just answered 200 'erased' had a live account
    carrying their real email address.)

    One seam, nothing stand-in: the person's request is held just before
    the lock. The erasures are the real route, on the real lock."""
    from app.services import signup_gate

    # One seat over the count: it goes to the next person in, and the
    # beta is full again — this person joins the queue, first in line.
    cap = _seats(db) + 1
    _set_cap(monkeypatch, cap)
    holder = (uuid.uuid4(), _unique_email("holder-leaving"))
    assert _hit(client, *holder).status_code == 200, "the seat-holder is admitted"
    person = (uuid.uuid4(), _unique_email("left-mid-request"))
    r = _hit(client, *person)
    assert r.status_code == 403 and r.json()["position"] == 1

    real_lock = signup_gate.take_admission_lock
    at_the_lock, resume, spent = threading.Event(), threading.Event(), []

    def hold_before_the_lock(svc):
        if not spent:  # this person's request, once; everything else passes
            spent.append(1)
            at_the_lock.set()
            resume.wait(_BURST_LIMIT_SECONDS)
        return real_lock(svc)

    monkeypatch.setattr(signup_gate, "take_admission_lock", hold_before_the_lock)
    got = []

    def ask():
        try:
            resp = _hit(client, *person)
            got.append((resp.status_code, resp.json()))
        except Exception as exc:  # noqa: BLE001 — reported by the asserts below
            got.append(("EXC", repr(exc)))

    other_tab = threading.Thread(target=ask)
    other_tab.start()
    try:
        assert at_the_lock.wait(_BURST_LIMIT_SECONDS), (
            "the request never reached the lock"
        )
        # The real erasure, to completion: its own lock call passes through.
        r = client.delete("/api/v1/account/delete", headers=_bearer(*person))
        assert r.status_code == 200 and r.json()["status"] == "erased", r.text
        # Then an account is deleted, and with the cap already one seat
        # over the count a seat is open — for the first in line.
        r = client.delete("/api/v1/account/delete", headers=_bearer(*holder))
        assert r.status_code == 200 and r.json()["status"] == "erased", r.text
        assert _seats(db) == cap - 1
    finally:
        resume.set()
        other_tab.join(_BURST_LIMIT_SECONDS + 5)
    assert len(got) == 1, "the held request never finished"

    assert got[0][0] == 401, (
        f"the request answered {got[0]} after the person's erasure — a "
        "second read that returns an already loaded row misses the tombstone"
    )
    assert db.get(User, person[0]) is None, (
        "a person who was told 'erased' has a users row"
    )
    from app.models import SignupWaitlist

    rows = db.query(SignupWaitlist).filter(SignupWaitlist.supabase_uid == person[0]).all()
    assert len(rows) == 1 and rows[0].left_at is not None, (
        "the tombstoned row stays, and no new place in line appears"
    )


def _assert_erased(db, uid: uuid.UUID) -> None:
    """What an 'erased' answer must leave behind: no live account, no
    Profile row, no place in line (a waitlist row, if any, is a tombstone)."""
    from app.models import SignupWaitlist

    row = db.get(User, uid)
    assert row is None or (not row.is_active and row.email.startswith("erased-")), (
        f"a live users row survives an erasure: {row and (row.email, row.is_active)}"
    )
    assert db.query(Profile).filter(Profile.user_id == uid).count() == 0, (
        "a Profile row survives an erasure"
    )
    assert (
        db.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == uid, SignupWaitlist.left_at.is_(None))
        .count()
        == 0
    ), "a place in line survives an erasure"


def test_ac_5_burst_sixteen_erasures_at_once(client, db, monkeypatch):
    """Sixteen waiting people delete their accounts at the same moment:
    every DELETE answers 200 'erased' and nothing else. (At 2cdb7c4 on
    Postgres six of sixteen answered 500 after 30 s: the request session
    held its connection while the erasure's own service session waited
    for one.) Their tokens then meet 401, and nobody has a users row or
    a place in line."""
    _set_cap(monkeypatch, _seats(db))  # full
    people = _landing(16)
    asks = [("get", _APP_PAGE_PATHS[0], _bearer(*person)) for person in people]
    out = _release(client, asks)
    assert all(code == 403 for code, _, _ in out), _tally(out)

    out = _release(client, [_erasure(person) for person in people])
    assert all(code == 200 and body["status"] == "erased" for code, body, _ in out), (
        _tally(out)
    )
    out = _release(client, asks)
    assert all(code == 401 for code, _, _ in out), _tally(out)
    assert _waiting(db) == 0, "everyone left: nobody is in line"
    for uid, _ in people:
        _assert_erased(db, uid)


def test_ac_5_burst_erasure_and_admission_at_once(client, db, monkeypatch):
    """Deletion before, during and after the person's own admission — on
    real threads, no seam. Six rounds: the first in line gets a seat and
    at the same moment sends three requests and three erasures of their
    own account; then sixteen people do it together. Whichever order
    each person's requests land in, 'erased' is true afterwards.

    A request of a person whose account is being erased at that instant
    may answer 404: the auth passed, and the Profile was gone by the
    time the handler read it."""
    path = _APP_PAGE_PATHS[0]
    for _ in range(6):
        full = _seats(db)
        _set_cap(monkeypatch, full)  # full: this person joins the queue
        person = _landing(1)[0]
        r = _hit(client, *person)
        assert r.status_code == 403 and r.json()["position"] == 1
        _set_cap(monkeypatch, full + 1)  # a seat is open for them

        out = _release(client, [("get", path, _bearer(*person))] * 3 + [_erasure(person)] * 3)
        assert all(code in (200, 401, 404) for code, _, _ in out[:3]), _tally(out)
        assert all(code in (200, 401) for code, _, _ in out[3:]), _tally(out)
        assert _hit(client, *person).status_code == 401, "erased: 401 from here on"
        _assert_erased(db, person[0])

    _set_cap(monkeypatch, _seats(db))  # full
    crowd = _landing(16)
    out = _release(client, [("get", path, _bearer(*person)) for person in crowd])
    assert all(code == 403 for code, _, _ in out), _tally(out)
    _set_cap(monkeypatch, _seats(db) + 16)  # a seat for everyone
    calls = []
    for person in crowd:
        calls += [("get", path, _bearer(*person))] * 2 + [_erasure(person)]
    out = _release(client, calls)
    assert {code for code, _, _ in out} <= {200, 401, 404}, _tally(out)
    assert all(code in (200, 401) for code, _, _ in out[2::3]), _tally(out)
    out = _release(client, [("get", path, _bearer(*person)) for person in crowd])
    assert all(code == 401 for code, _, _ in out), _tally(out)
    for uid, _ in crowd:
        _assert_erased(db, uid)


def test_ac_5_burst_erasure_retried_after_503(client, db, monkeypatch):
    """An erasure whose identity delete failed (503, place kept) and is
    retried while more of the same person's are in flight: exactly the
    two failed identity deletes answer 503 with nothing changed, the
    place goes exactly once, the person behind moves up one, and the
    token then meets 401."""
    from app.models import SignupWaitlist
    from app.services import supabase_admin

    _set_cap(monkeypatch, _seats(db))  # full
    person, behind = _landing(2)
    r = _hit(client, *person)
    assert r.status_code == 403 and r.json()["position"] == 1
    r = _hit(client, *behind)
    assert r.status_code == 403 and r.json()["position"] == 2

    calls = []
    guard = threading.Lock()

    def identity_service_flaky(uid: str) -> bool:
        with guard:
            calls.append(uid)
            return len(calls) > 2  # the first two identity erasures fail

    monkeypatch.setattr(supabase_admin, "delete_user", identity_service_flaky)
    out = _release(client, [_erasure(person)] * 5)
    codes = sorted(code for code, _, _ in out)
    assert set(codes) <= {200, 401, 503} and codes.count(503) == 2, _tally(out)
    assert codes.count(200) >= 1, f"no erasure succeeded: {_tally(out)}"

    assert _hit(client, *person).status_code == 401, "erased: 401 from here on"
    r = _hit(client, *behind)
    assert r.status_code == 403 and r.json()["position"] == 1, (
        f"the person behind moves up exactly one: {r.status_code}"
    )
    _assert_erased(db, person[0])
    rows = db.query(SignupWaitlist).filter(SignupWaitlist.supabase_uid == person[0]).all()
    assert len(rows) == 1 and rows[0].left_at is not None, "left once, as a tombstone"


def test_ac_5_erasure_does_not_stop_the_api(client, db, monkeypatch):
    """An erasure must not stop the API. The identity delete is a real
    network call. The route used to run on the event loop without
    awaiting anything, so while that call ran every other request stood
    still; the seat holders' auth kept their pooled connections (the
    pool is 5 + 10), and the erasure's own second session then waited
    30 s for one on the blocked loop: 500 after the identity was already
    deleted, and the person's place in line left behind as a ghost
    (review round 2).

    Twelve seat holders open the app page (36 requests) at the same
    moment as a waiting person's erasure: every answer is 200, within
    the time limit, and the queue row has left_at set.

    The identity delete here takes half a second and, like a slow real
    one, long enough for the pool to fill behind it (up to one second
    more) — so the test is the condition itself, not a race it hopes
    to win. The burst tests at 2cdb7c4 + 97f6dff passed by timing: with
    an instant stub the loop was never blocked long enough."""
    from app.models import SignupWaitlist
    from app.services import supabase_admin

    _set_cap(monkeypatch, _seats(db) + 12)
    holders = _landing(12)
    for person in holders:
        assert _hit(client, *person).status_code == 200, "twelve seat holders"
    _set_cap(monkeypatch, _seats(db))  # full
    waiting = _landing(1)[0]
    r = _hit(client, *waiting)
    assert r.status_code == 403 and r.json()["position"] == 1

    # The app's engine takes QueuePool's defaults — 5 + 10 connections,
    # a 30 s checkout timeout (app/core/database.py passes no pool
    # arguments); the public accessors guard the constant.
    assert engine.pool.size() == 5 and engine.pool.timeout() == 30
    pool_full = 5 + 10

    def identity_delete_while_the_pool_fills(uid: str) -> bool:
        time.sleep(0.5)
        deadline = time.monotonic() + 1
        while engine.pool.checkedout() < pool_full and time.monotonic() < deadline:
            time.sleep(0.01)
        return True

    monkeypatch.setattr(supabase_admin, "delete_user", identity_delete_while_the_pool_fills)
    calls = [call for person in holders for call in _first_wave([person])]
    out = _release(client, [_erasure(waiting)] + calls)
    assert all(code == 200 for code, _, _ in out), _tally(out)
    assert out[0][1]["status"] == "erased", out[0]

    row = (
        db.query(SignupWaitlist)
        .filter(SignupWaitlist.supabase_uid == waiting[0])
        .one()
    )
    assert row.left_at is not None, "the erasure completed: the person has left the queue"
    assert db.get(User, waiting[0]) is None, "no users row for the erased person"
    assert _hit(client, *waiting).status_code == 401, "erased: 401 from here on"


def test_ac_5_two_erasures_of_one_person_in_parallel(client, db, monkeypatch, caplog):
    """On a worker thread two erasures of the same person can truly run
    at once; on the event loop they ran one after the other. Three
    erasures of a seat holder who has a CV, three of a waiting person,
    and the holder's own page load, all at the same moment, the identity
    delete taking a quarter of a second: every erasure answers 200, the
    CV row and its file are gone, nobody is left live or in line, and
    the route raises no INCOMPLETE alarm."""
    from app.models import SignupWaitlist
    from app.services import supabase_admin
    from app.services.file_service import FileService

    monkeypatch.setattr(FileService, "validate_pdf", staticmethod(lambda content: None))
    monkeypatch.setattr(
        FileService,
        "extract_text_from_pdf",
        staticmethod(lambda content: content[len(b"%PDF-1.4 "):].decode()),
    )
    _set_cap(monkeypatch, None)
    holder = _landing(1)[0]
    assert _hit(client, *holder).status_code == 200
    cv = b"%PDF-1.4 A CV on file for the person who erases their account."
    r = client.post(
        "/api/v1/profile/upload",
        headers=_bearer(*holder),
        files={"file": ("cv.pdf", cv, "application/pdf")},
    )
    assert r.status_code in (200, 202), r.text
    cv_path = db.query(Profile).filter(Profile.user_id == holder[0]).one().cv_file_path
    _set_cap(monkeypatch, _seats(db))  # full
    waiting = _landing(1)[0]
    assert _hit(client, *waiting).status_code == 403

    def identity_delete_takes_a_moment(uid: str) -> bool:
        time.sleep(0.25)
        return True

    monkeypatch.setattr(supabase_admin, "delete_user", identity_delete_takes_a_moment)
    out = _release(
        client,
        [_erasure(holder)] * 3 + [_erasure(waiting)] * 3 + _first_wave([holder]),
    )
    assert {code for code, _, _ in out} <= {200, 401, 404}, _tally(out)
    # An erasure that arrives after another one finished meets 401.
    for answers in (out[:3], out[3:6]):
        assert all(code in (200, 401) for code, _, _ in answers) and 200 in [
            code for code, _, _ in answers
        ], answers

    _assert_erased(db, holder[0])
    _assert_erased(db, waiting[0])
    assert not Path(cv_path).exists(), "the CV file is gone"
    rows = db.query(SignupWaitlist).filter(SignupWaitlist.supabase_uid == waiting[0]).all()
    assert len(rows) == 1 and rows[0].left_at is not None, "left once, as a tombstone"
    assert not [m for m in (rec.getMessage() for rec in caplog.records) if "INCOMPLETE" in m], (
        "a false INCOMPLETE alarm was raised"
    )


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
