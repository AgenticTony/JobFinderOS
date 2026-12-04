"""REG3 — manual job creator: a user's OWN manual job reaches their
matching; nobody else's out-of-scope manual job does.

The 2026-08-30 beta review left REG3 open (P2) because exempting manual
jobs from the PIPE-16 scope gate without knowing WHO created them would
also admit every OTHER user's blank-location pastes into this user's AI
window — the exact spend leak the gate exists to stop. The fix keys the
exemption on a NEW per-user table, manual_job_creators, so the shared
job_postings row stays creator-blind and only the creator is exempt.

Four acceptance checks, one per contract item:

  AC-1  schema — the table (not a job_postings column), one _reg3_
        migration revising the single head, RLS membership, no backfill;
  AC-2  the POST /api/v1/jobs/ seam — job + creator row in ONE commit,
        no creator identity in any response, B's request session sees
        the job but zero creator rows (Postgres);
  AC-3  the matching/stats seams — the ONE exemption predicate, the AI
        window and Hunted counts for creator vs stranger, the gates the
        exemption must NOT bypass, the cache key, the egress pin, the
        docstring and the review-tracker line;
  AC-4  erasure — creator rows die with the account on the request
        session, jobs stay in the shared pool, job_postings grants
        unchanged, a rolled-back erasure leaves them in place.

Nothing here imports ManualJobCreator at module level: each check fails
on the base commit for its own stated reason (L1 red), not one shared
ImportError.
"""

import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.main import app

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"
REPO_ROOT = Path(__file__).resolve().parents[2]
REVIEW_TRACKER = REPO_ROOT / "docs" / "reviews" / "beta-code-review-2026-08-30.md"


@pytest.fixture(scope="module")
def client():
    """The app under TestClient — lifespan runs init_db (alembic head),
    exactly like every other route-level module in this suite."""
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db():
    """Fresh schema + empty tables per test (test_scope_gates' shape):
    Alembic owns the schema in production, so rebuild via create_all +
    stamp head, then clear every row for exact-count assertions."""
    from app.core.database import engine
    from app.core.orm import Base
    from app.models import (
        AIUsage,
        Application,
        ApplicationDraft,
        JobPosting,
        MatchResult,
        Profile,
        ScrapeRun,
        ScrapeWatermark,
        SystemLock,
        User,
    )
    from tests.conftest import stamp_alembic_head

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    stamp_alembic_head()
    session = SessionLocal()
    for model in (Application, ApplicationDraft, MatchResult, Profile,
                  JobPosting, AIUsage, ScrapeRun, ScrapeWatermark, SystemLock,
                  User):
        session.query(model).delete()
    session.commit()
    yield session
    session.rollback()
    session.close()
    engine.dispose()


# Shared little helpers -----------------------------------------------------


def _post_manual(client, title, location=None, description=None):
    """POST /api/v1/jobs/ — the manual-create seam. Returns the response."""
    return client.post(
        "/api/v1/jobs/",
        json={
            "title": title,
            "company": "Reg3 Corp",
            "location": location,
            "url": f"https://reg3.example/{uuid.uuid4().hex[:12]}",
            "description": description or "A real role with a real description.",
        },
    )


_IDENTITY_KEYS = {"creator", "created_by", "creator_id", "user_id", "owner", "owner_id"}


def _assert_no_creator_identity(payload, where, *user_ids):
    """No response names the creator — not as a field, not as an id."""
    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                assert k not in _IDENTITY_KEYS, (
                    f"{where}: field '{path}.{k}' exposes creator identity")
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(payload, where)
    dumped = json.dumps(payload, default=str)
    for uid in user_ids:
        assert str(uid) not in dumped and getattr(uid, "hex", "") not in dumped, (
            f"{where}: a user id appears in the payload")


def _onboarded(db, email, *, country="GB", municipalities='["London"]',
               queries='["developer"]', languages='["Swedish"]'):
    """An onboarded profile row (wizard output) plus its user — the user
    is looked up by email later by auth_client, so the route acts as the
    same person."""
    from app.models import Profile, User

    uid = uuid.uuid4()
    db.add(User(id=uid, email=email, hashed_password="test-only"))
    db.flush()
    db.add(Profile(
        is_active=1, user_id=uid, full_name="Reg3 Tester",
        cv_file_name="cv.pdf", cv_text="developer python",
        country=country, municipalities=municipalities,
        include_remote=0, remote_only=0,
        search_queries=queries, languages=languages,
    ))
    db.commit()
    return uid


def _job_row(db, *, title="Legacy Manual Dev", location=None):
    """A job_postings row seeded directly — the pre-migration shape of a
    manual job: source manual, no manual_job_creators row anywhere."""
    from app.models import JobPosting

    j = JobPosting(
        source="manual", source_id=str(uuid.uuid4())[:8], title=title,
        company="Acme", url=f"https://x/{uuid.uuid4().hex[:8]}", status="new",
        remote=0, location=location,
        description="A real role with a real description.",
    )
    db.add(j)
    db.commit()
    return j


def _fake_ai(monkeypatch, score=80):
    """A scripted AI service recording every job it is asked about
    (test_scope_gates' shape) — the spend evidence for AC-3."""
    from app.services import matcher_service
    from app.services.ai_service import AIService

    seen = {"jobs": [], "calls": []}

    def fake_match(profile_context, cv_text, job_description):
        title = job_description.split("\n")[0].replace("Title: ", "")
        if title not in seen["jobs"]:
            seen["jobs"].append(title)
        seen["calls"].append(title)
        return {"score": score, "reasoning": "ok", "recommendation": "apply",
                "confidence": "high", "matched_skills": ["Python"],
                "missing_skills": [], "transferable_skills": []}

    svc = AIService.__new__(AIService)
    svc.model = "glm-test"
    svc.match_job = fake_match
    monkeypatch.setattr(matcher_service, "ai_service_available", lambda: True)
    monkeypatch.setattr(matcher_service, "get_ai_service", lambda: svc)
    return seen


# --- AC-1: the schema ------------------------------------------------------


def _assert_manual_job_creators_shape(eng):
    """The table's contract shape: two columns, job_posting_id as the
    primary key, FK to job_postings ON DELETE CASCADE, FK to users with
    NO on-delete action (erasure tombstones users and deletes these rows
    explicitly), user_id indexed (the outcome_proposals/feedback
    convention) and of the users.id type."""
    from sqlalchemy import inspect

    insp = inspect(eng)
    assert "manual_job_creators" in insp.get_table_names()
    cols = {c["name"]: c for c in insp.get_columns("manual_job_creators")}
    assert set(cols) == {"job_posting_id", "user_id"}, (
        f"columns are {sorted(cols)} — the table maps job -> creator, "
        "nothing else")
    assert cols["job_posting_id"]["primary_key"], (
        "job_posting_id must be the primary key: one creator per manual job")
    assert not cols["user_id"]["primary_key"]
    assert cols["user_id"]["nullable"] is False
    users_id = {c["name"]: c for c in insp.get_columns("users")}["id"]
    assert str(cols["user_id"]["type"]) == str(users_id["type"]), (
        "user_id must be the users.id type (Uuid)")
    fks = {fk["constrained_columns"][0]: fk
           for fk in insp.get_foreign_keys("manual_job_creators")}
    assert set(fks) == {"job_posting_id", "user_id"}
    assert fks["job_posting_id"]["referred_table"] == "job_postings"
    assert fks["job_posting_id"]["referred_columns"] == ["id"]
    assert fks["job_posting_id"].get("options", {}).get("ondelete") == "CASCADE", (
        "a deleted job_postings row must take its creator row with it")
    assert fks["user_id"]["referred_table"] == "users"
    assert fks["user_id"]["referred_columns"] == ["id"]
    assert not fks["user_id"].get("options", {}).get("ondelete"), (
        "NO on-delete action on users — erasure tombstones the users row "
        "(MIG-WO2) and deletes manual_job_creators rows explicitly (AC-4)")
    assert any("user_id" in i["column_names"]
               for i in insp.get_indexes("manual_job_creators")), (
        "user_id must be indexed — the creator lookups are per-user")


def test_ac_1(tmp_path):
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    from app.core import rls_sql

    # ONE new migration whose file name contains _reg3_, revising the
    # CURRENT single head — the revision graph stays single-headed.
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    heads = script.get_heads()
    assert len(heads) == 1, f"the revision graph has {len(heads)} heads"

    reg3 = [
        rev for rev in script.walk_revisions()
        if "_reg3_" in Path(script.get_revision(rev.revision).path).name
    ]
    assert len(reg3) == 1, (
        f"expected exactly one _reg3_ migration, found "
        f"{[Path(script.get_revision(r.revision).path).name for r in reg3]}")
    reg3 = reg3[0]
    parent = reg3.down_revision
    assert isinstance(parent, str) and parent, (
        "the _reg3_ migration must revise an explicit parent revision")
    assert parent in {rev.revision for rev in script.walk_revisions()}, (
        "the parent must be an existing revision — never a relative '-1'")

    # The whole rehearsal runs on a THROWAWAY SQLite file in tmp_path —
    # never the suite database (conftest owns that one).
    url = f"sqlite:///{tmp_path / 'reg3_migration.db'}"
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "head")
    eng = create_engine(url)
    try:
        _assert_manual_job_creators_shape(eng)
        # job_postings itself gains NO column referencing users — who
        # created a manual job is NOT shared-pool data (REG3's rule).
        insp = inspect(eng)
        jp_cols = {c["name"] for c in insp.get_columns("job_postings")}
        assert not ({"user_id", "created_by"} & jp_cols), (
            f"job_postings grew a creator-ish column: {jp_cols}")
        assert all(fk["referred_table"] != "users"
                   for fk in insp.get_foreign_keys("job_postings")), (
            "job_postings must carry no FK to users")
    finally:
        eng.dispose()

    # Downgrade to the EXPLICIT parent revision read from the script
    # directory — the relative '-1' trap (tests/test_pipeline_concurrency
    # documents the failure mode) — and the table is gone.
    command.downgrade(cfg, parent)
    eng = create_engine(url)
    try:
        assert "manual_job_creators" not in inspect(eng).get_table_names(), (
            "downgrade must drop manual_job_creators")
    finally:
        eng.dispose()

    # Upgrade again — and this time with a PRE-EXISTING manual job in the
    # pool: existing jobs get NO creator row (no backfill — there is no
    # way to know who pasted them, and a guessed row would exempt the
    # wrong user).
    legacy_uid = uuid.uuid4().hex  # sa.Uuid stores CHAR(32) on SQLite
    eng = create_engine(url)
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO users (id, email, hashed_password, is_active, "
                "is_superuser, is_verified, created_at) VALUES "
                "(:id, :email, 'x', 1, 0, 0, '2026-01-01 00:00:00')"),
                {"id": legacy_uid, "email": f"legacy-{legacy_uid[:8]}@test.example"})
            conn.execute(text(
                "INSERT INTO job_postings (source, title, url, remote, "
                "status, scraped_at, created_at, updated_at) VALUES "
                "('manual', 'Pre-existing manual job', 'https://x/legacy', "
                "0, 'new', '2026-01-01 00:00:00', '2026-01-01 00:00:00', "
                "'2026-01-01 00:00:00')"))
    finally:
        eng.dispose()

    command.upgrade(cfg, "head")
    eng = create_engine(url)
    try:
        _assert_manual_job_creators_shape(eng)
        with eng.connect() as conn:
            creators = conn.execute(
                text("SELECT count(*) FROM manual_job_creators")).scalar()
            jobs = conn.execute(
                text("SELECT count(*) FROM job_postings")).scalar()
        assert creators == 0, "the migration must NOT backfill creator rows"
        assert jobs == 1, "the migration must not touch job_postings rows"
    finally:
        eng.dispose()

    # The ORM model declares the same table and is registered on the
    # shared Base (create_all-built test schemas must match the
    # migration's shape).
    from app.models import ManualJobCreator
    from app.models.job import ManualJobCreator as DeclaredInJobModule
    from app.core.orm import Base

    assert DeclaredInJobModule is ManualJobCreator, (
        "ManualJobCreator is declared in app/models/job.py and re-exported "
        "by app/models/__init__.py")
    assert ManualJobCreator.__table__.metadata is Base.metadata
    assert "manual_job_creators" in Base.metadata.tables
    tbl = ManualJobCreator.__table__
    assert tbl.name == "manual_job_creators"
    assert [c.name for c in tbl.primary_key.columns] == ["job_posting_id"]
    model_fks = {fk.parent.name: fk for fk in tbl.foreign_keys}
    assert model_fks["job_posting_id"].target_fullname == "job_postings.id"
    assert model_fks["job_posting_id"].ondelete == "CASCADE"
    assert model_fks["user_id"].target_fullname == "users.id"
    assert model_fks["user_id"].ondelete is None

    # RLS: the per-user own_rows treatment, NOT the shared job_postings
    # one — request sessions read only their own creator rows.
    assert "manual_job_creators" in rls_sql.USER_TABLES
    assert "manual_job_creators" in rls_sql.ALL_RLS_TABLES
    assert "job_postings" not in rls_sql.USER_TABLES
    assert "job_postings" in rls_sql.SHARED_READ_TABLES

    # Still exactly one head after everything.
    assert len(script.get_heads()) == 1


# --- AC-2: the create seam -------------------------------------------------


def test_ac_2(client, db):
    from sqlalchemy import text

    from app.core.database import RequestSessionLocal, engine
    from app.models import JobPosting, ManualJobCreator
    from tests.auth_helpers import auth_client, get_or_create_user

    a_email = f"reg3-a-{uuid.uuid4().hex[:8]}@test.example"
    b_email = f"reg3-b-{uuid.uuid4().hex[:8]}@test.example"
    a_uid = get_or_create_user(a_email)
    b_uid = get_or_create_user(b_email)

    # A pastes a job — the creator row records the AUTHENTICATED user.
    auth_client(client, a_email)
    r = _post_manual(client, "Same Commit Job A")
    assert r.status_code == 201, r.text
    body = r.json()
    a_job_id = body["id"]
    _assert_no_creator_identity(body, "POST /jobs/ response", a_uid, b_uid)

    row = db.query(ManualJobCreator).filter_by(job_posting_id=a_job_id).one()
    assert row.user_id == a_uid, (
        "the creator row must record the authenticated user's id")

    # Scraped jobs get no creator row — only manual entry creates one.
    scraped = JobPosting(
        source="arbeitnow", source_id=f"r3-{uuid.uuid4().hex[:8]}",
        title="Scraped Job", company="Board",
        url=f"https://board.example/{uuid.uuid4().hex[:8]}",
    )
    db.add(scraped)
    db.commit()
    assert db.query(ManualJobCreator).filter_by(
        job_posting_id=scraped.id).count() == 0, (
        "a scraped job must never grow a creator row")

    # The listing and the detail carry no creator field and no user id —
    # checked from ANOTHER user's vantage (the stricter view).
    auth_client(client, b_email)
    listing = client.get("/api/v1/jobs/")
    assert listing.status_code == 200
    assert any(j["id"] == a_job_id for j in listing.json())
    _assert_no_creator_identity(listing.json(), "GET /jobs/", a_uid, b_uid)
    detail = client.get(f"/api/v1/jobs/{a_job_id}")
    assert detail.status_code == 200
    _assert_no_creator_identity(detail.json(), "GET /jobs/{id}", a_uid, b_uid)

    # The Postgres half of the isolation proof — skipped on SQLite
    # exactly as tests/test_rls.py skips: RLS is Postgres-only; the
    # migration and the request-session listener no-op on SQLite, where
    # this suite runs. A plain guard (NOT pytest.skip) so the check
    # stays red on the base commit.
    if engine.dialect.name == "postgresql":
        with RequestSessionLocal() as s:
            s.info["rls_sub"] = b_uid
            n = s.execute(
                text("SELECT count(*) FROM manual_job_creators")).scalar()
            assert n == 0, (
                "B's request session must read ZERO manual_job_creators "
                f"rows after A created a manual job (saw {n})")
            seen = s.execute(
                text("SELECT count(*) FROM job_postings WHERE id = :j"),
                {"j": a_job_id}).scalar()
            assert seen == 1, (
                "the job itself is shared-pool data — B still sees it")

    # The binding is per-user: B's own paste records B, not A.
    r_b = _post_manual(client, "Same Commit Job B")
    assert r_b.status_code == 201, r_b.text
    b_job_id = r_b.json()["id"]
    assert db.query(ManualJobCreator).filter_by(
        job_posting_id=b_job_id).one().user_id == b_uid

    # ONE commit: with the creator write forced to fail, the request
    # fails and job_postings gains NO row — there is never a creator-less
    # manual job, and never a job whose creator row landed separately.
    from sqlalchemy import event

    def _bomb(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO MANUAL_JOB_CREATORS"):
            raise RuntimeError("reg3 test: creator write failed")

    event.listen(engine, "before_cursor_execute", _bomb)
    try:
        with pytest.raises(Exception, match="creator write failed"):
            _post_manual(client, "Commit Bomb Job")
    finally:
        event.remove(engine, "before_cursor_execute", _bomb)

    # rollback (not just expire_all) ends this session's read snapshot,
    # so the next query sees what the failed request actually committed
    db.rollback()
    assert db.query(JobPosting).filter(
        JobPosting.title == "Commit Bomb Job").count() == 0, (
        "the job insert must roll back with the failed creator write — "
        "job + creator row are one atomic commit")


# --- AC-3: matching + stats ------------------------------------------------


def test_ac_3(client, db, monkeypatch):
    from sqlalchemy import event

    from app.core.database import engine
    from app.crud import _POOL_FEED_CACHE, get_stats
    from app.models import ManualJobCreator, MatchResult, Profile
    from app.services import matcher_service
    from app.services.pipeline import stored_job_in_user_scope

    # The exemption lives in ONE place, and its REG3 debt note is paid:
    # the docstring no longer defers the fix and names the table it
    # keyed on.
    doc = stored_job_in_user_scope.__doc__ or ""
    assert "NOT safe until" not in doc, (
        "stored_job_in_user_scope's docstring still carries the open-REG3 "
        "'NOT safe until' paragraph")
    assert "manual_job_creators" in doc, (
        "the docstring must name manual_job_creators — the exemption's key")

    # The review tracker gets its line in section IV.5.
    review = REVIEW_TRACKER.read_text()
    iv5 = review.split("## IV.5")[1].split("## IV.6")[0]
    assert "REG3 — FIXED" in iv5, (
        "docs/reviews/beta-code-review-2026-08-30.md section IV.5 must "
        "mark REG3 fixed")
    assert "reg3-manual-job-creator" in iv5

    # Two users with the SAME strictly-local scope — byte-identical
    # scope_ctx (same queries, same languages) is what makes the cache
    # and gate assertions below honest.
    a_email = f"reg3-ma-{uuid.uuid4().hex[:8]}@test.example"
    b_email = f"reg3-mb-{uuid.uuid4().hex[:8]}@test.example"
    a_uid = _onboarded(db, a_email)
    b_uid = _onboarded(db, b_email)

    from tests.auth_helpers import auth_client

    auth_client(client, a_email)
    j_blank = _post_manual(client, "Blank Location Dev", None).json()
    j_foreign = _post_manual(client, "Foreign City Dev", "New York, USA").json()
    j_fit = _post_manual(client, "London Fit Dev", "London, UK").json()
    j_lang = _post_manual(
        client, "Software Entwickler", None,
        description="Wir suchen einen Entwickler für unser Team und mit "
                    "modernem Stack.").json()
    j_dup1 = _post_manual(client, "Twin Dev", None).json()
    j_dup2 = _post_manual(client, "Twin Dev", None).json()
    j_legacy = _job_row(db)  # manual, blank location, NO creator row

    mine = {j["id"] for j in (j_blank, j_foreign, j_fit, j_lang, j_dup1, j_dup2)}
    creator_ids = {
        r[0] for r in db.query(ManualJobCreator.job_posting_id)
        .filter(ManualJobCreator.user_id == a_uid).all()
    }
    assert creator_ids == mine, "exactly A's six pastes carry creator rows"
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == b_uid).count() == 0

    # --- A's run: the creator's own manual jobs reach the AI window --
    ai_a = _fake_ai(monkeypatch)
    profile_a = db.query(Profile).filter(Profile.user_id == a_uid).one()
    matcher_service.run_matching(db, profile=profile_a, user_id=a_uid)

    assert set(ai_a["jobs"]) == {
        "Blank Location Dev",   # blank location, A's own paste -> exempt
        "Foreign City Dev",     # foreign city, A's own paste -> exempt
        "London Fit Dev",       # genuinely in scope -> today's behaviour
        "Twin Dev",             # one of the twins (the other is a dupe)
    }, f"AI evaluations spent on: {ai_a['jobs']}"

    def _rows(uid, job_id):
        return db.query(MatchResult).filter(
            MatchResult.user_id == uid, MatchResult.job_id == job_id)

    for j in (j_blank, j_foreign, j_fit):
        kept = _rows(a_uid, j["id"]).all()
        assert len(kept) == 1 and kept[0].score == 80 and (
            kept[0].dismissed_reason is None), (
            f"{j['title']}: expected one kept match for the creator")

    twins = (j_dup1, j_dup2)
    kept = [j for j in twins
            if any(m.dismissed_reason is None for m in _rows(a_uid, j["id"]))]
    dupes = [j for j in twins
             if any(m.dismissed_reason == "duplicate"
                    for m in _rows(a_uid, j["id"]))]
    assert len(kept) == 1 and len(dupes) == 1, (
        "the dedupe gate still applies to the creator's manual jobs: one "
        "twin matched, the other dismissed as a duplicate")

    # The exemption bypasses ONLY the scope gate:
    #  - a manual job with NO creator row is gated exactly as today;
    #  - the language gate still drops the creator's German paste.
    assert _rows(a_uid, j_legacy.id).count() == 0, (
        "a manual job with no manual_job_creators row must stay gated")
    assert _rows(a_uid, j_lang["id"]).count() == 0, (
        "the language gate must still apply to the creator's own paste")

    # --- B's run: nobody else's out-of-scope manual job --------------
    ai_b = _fake_ai(monkeypatch)
    profile_b = db.query(Profile).filter(Profile.user_id == b_uid).one()
    matcher_service.run_matching(db, profile=profile_b, user_id=b_uid)

    assert set(ai_b["jobs"]) == {"London Fit Dev"}, (
        f"B's AI window saw {ai_b['jobs']} — a manual job whose location "
        "fits B's scope still reaches B, and NOTHING of A's out-of-scope "
        "pastes does")
    assert _rows(b_uid, j_fit["id"]).count() == 1
    for j in (j_blank, j_foreign, j_lang, j_dup1, j_dup2):
        assert _rows(b_uid, j["id"]).count() == 0, (
            f"{j['title']}: no match row, no dismissal row, no AI slot "
            "for the stranger's manual job")
    assert _rows(b_uid, j_legacy.id).count() == 0

    # --- Hunted counts, A's stats BEFORE B's --------------------------
    # Same pool version (matching flips job.status, which the feed cache
    # probe never reads) and the same hour bucket — so a cache key that
    # ignored the user id would serve A's counts to B.
    _POOL_FEED_CACHE.clear()
    stats_a = get_stats(db, user_id=a_uid)
    stats_b = get_stats(db, user_id=b_uid)
    assert stats_a["jobs_total"] == 6, (
        f"A's Hunted total is {stats_a['jobs_total']} — every one of A's "
        "own manual jobs (incl. the German paste and both twins), with "
        "the creator-less legacy job excluded")
    assert stats_b["jobs_total"] == 1, (
        f"B's Hunted total is {stats_b['jobs_total']} — the same scope as "
        "A, so only the genuinely-in-scope job counts; A's pastes must "
        "not leak into B's numbers")

    # --- the egress pin: get_stats never loads job_postings.description
    _POOL_FEED_CACHE.clear()
    captured = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        captured.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        get_stats(db, user_id=a_uid)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    assert any("job_postings.remote" in s for s in captured), (
        "the slim pool scan ran (the cache was cleared) — the pin below "
        "is not vacuous")
    leaking = [s for s in captured if "job_postings.description" in s]
    assert not leaking, (
        f"get_stats selected job_postings.description ({leaking[0][:80]}…) "
        "— the 2026-09-11 egress incident's exact shape")


# --- AC-4: erasure ---------------------------------------------------------


def test_ac_4(client, db, monkeypatch):
    import inspect as py_inspect

    from sqlalchemy import event

    from app.api.v1 import account as account_api
    from app.core import rls_sql
    from app.core.database import engine
    from app.models import JobPosting, ManualJobCreator, User
    from tests.auth_helpers import auth_client, get_or_create_user, stub_supabase_delete

    # Structural pins: erasure stays on the REQUEST session (no service
    # factory), and job_postings' grants are exactly today's — the new
    # table changed nothing about the shared pool's exposure.
    src = py_inspect.getsource(account_api._erase_local_rows)
    assert "SessionLocal" not in src, (
        "_erase_local_rows must run on the request session it is handed — "
        "no service session")
    assert "manual_job_creators" in rls_sql.USER_TABLES
    assert "job_postings" not in rls_sql.USER_TABLES
    assert "job_postings" in rls_sql.SHARED_READ_TABLES
    rls_src = py_inspect.getsource(rls_sql)
    assert "GRANT INSERT ON job_postings TO authenticated" in rls_src
    assert "GRANT UPDATE ON job_postings" not in rls_src
    assert "GRANT DELETE ON job_postings" not in rls_src

    stub_supabase_delete(monkeypatch)  # the identity half (conftest stubs True too)

    a_email = f"reg3-ea-{uuid.uuid4().hex[:8]}@test.example"
    b_email = f"reg3-eb-{uuid.uuid4().hex[:8]}@test.example"
    a_uid = get_or_create_user(a_email)
    b_uid = get_or_create_user(b_email)

    auth_client(client, a_email)
    ja = _post_manual(client, "Erasure Survivor One", None).json()["id"]
    jb = _post_manual(client, "Erasure Survivor Two", "London, UK").json()["id"]
    auth_client(client, b_email)
    jbee = _post_manual(client, "B Keeps This", None).json()["id"]

    assert {r[0] for r in db.query(ManualJobCreator.job_posting_id)
            .filter(ManualJobCreator.user_id == a_uid)} == {ja, jb}

    # Erase A through the real route (storage/Supabase stubbed the way
    # the existing erasure tests do) — header back on A first.
    auth_client(client, a_email)
    r = client.delete("/api/v1/account/delete")
    assert r.status_code == 200, r.text

    # end the read snapshot this session opened above — the assertions
    # must see the route's committed deletes
    db.rollback()
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == a_uid).count() == 0, (
        "the erased user's manual_job_creators rows died with the account")
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == b_uid).count() == 1, (
        "another user's creator rows are untouched")
    # No user is exempted for those jobs anymore.
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.job_posting_id.in_([ja, jb])).count() == 0
    # The job rows stay in the shared pool.
    assert db.query(JobPosting).filter(
        JobPosting.id.in_([ja, jb, jbee])).count() == 3
    # The users row is the tombstone erasure always leaves.
    a_row = db.query(User).filter(User.id == a_uid).one()
    assert a_row.is_active is False and a_row.email.startswith("erased-")

    # A FAILED erasure that rolls back leaves the creator rows in place:
    # they die inside the children-first commit, never before it.
    c_email = f"reg3-ec-{uuid.uuid4().hex[:8]}@test.example"
    get_or_create_user(c_email)
    auth_client(client, c_email)
    jc = _post_manual(client, "Rollback Keeps Creator", None).json()["id"]

    def _bomb(conn, cursor, statement, parameters, context, executemany):
        s = statement.lstrip().upper()
        if s.startswith("DELETE") and "FROM PROFILES" in s:
            raise RuntimeError("reg3 test: erasure failed mid-cascade")

    event.listen(engine, "before_cursor_execute", _bomb)
    try:
        with pytest.raises(Exception, match="erasure failed mid-cascade"):
            client.delete("/api/v1/account/delete")
    finally:
        event.remove(engine, "before_cursor_execute", _bomb)

    db.rollback()
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.job_posting_id == jc).count() == 1, (
        "a rolled-back erasure must leave the creator rows in place")
    assert db.query(JobPosting).filter(JobPosting.id == jc).count() == 1, (
        "the job row is shared-pool data — a failed erasure never touches it")
