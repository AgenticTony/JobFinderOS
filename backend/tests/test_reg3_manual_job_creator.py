"""REG3 — a user's own manual job reaches their matching; nobody else's
out-of-scope one does.

The beta review's IV.5 note (live-confirmed, P2): manual jobs carry
blank or loose locations by design — the user pasted them from a site
we do not scrape — so the PIPE-16 scope gate skipped the creator's OWN
job: invisible, unapproachable. The blanket source-'manual' exemption
was reverted because it admitted every OTHER user's pastes into this
user's AI window. The fix is provenance in its own table.

Four contract tests (AC-1..AC-4), one module-level function each:

  AC-1  the manual_job_creators migration: shape (PK, both FKs, their
        ON DELETE actions), the RLS list, no job_postings column, no
        backfill, a clean downgrade to the revision it revises, and a
        still-single-headed revision graph.
  AC-2  POST /api/v1/jobs/ writes job + creator row in ONE commit;
        scraped jobs get no creator row; who created a job is never
        exposed; on Postgres another user's request session reads zero
        creator rows.
  AC-3  the scope-gate exemption: creator-only, one query per caller,
        language/dedupe gates still applied, the slim column load kept,
        and the feed cache keyed by user.
  AC-4  erasure deletes the creator rows (job rows stay), another
        user's rows are untouched, and a rolled-back erasure leaves
        them in place.

Migration integration runs on THROWAWAY SQLite files under tmp_path —
never the suite database conftest owns.
"""

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect

from app.core.database import SessionLocal, engine
from app.main import app

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"
REVIEW_DOC = Path(__file__).resolve().parents[2] / "docs/reviews/beta-code-review-2026-08-30.md"

# The migration's own identifier, derived from the script directory so a
# later migration stacked on top cannot silently redirect anything.
REG3_FILE_MARK = "_reg3_"


class _ErasureCascadeFailure(RuntimeError):
    """Injected mid-cascade erasure failure (see test_ac_4)."""


class _CreatorWriteFailure(RuntimeError):
    """Injected manual_job_creators write failure (see test_ac_2)."""


# ---------------------------------------------------------------- fixtures


@pytest.fixture()
def db():
    """Per-file session fixture (same shape as test_scope_gates): clean
    per-user data between tests, schema stays — Alembic owns it."""
    from app.core.orm import Base
    from app.models import (
        AIJob,
        AIUsage,
        Application,
        ApplicationDraft,
        JobPosting,
        ManualJobCreator,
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
                  JobPosting, ManualJobCreator, AIUsage, AIJob, ScrapeRun,
                  ScrapeWatermark, SystemLock, User):
        session.query(model).delete()
    session.commit()
    yield session
    session.rollback()
    session.close()
    engine.dispose()


@pytest.fixture()
def client(db):
    """The app's real lifespan (init_db → alembic + RLS) over the rebuilt
    schema — the erasure and job routes run exactly as in production."""
    with TestClient(app) as c:
        yield c
    engine.dispose()


# ---------------------------------------------------------------- helpers


def _onboarded_user(db, *, country="GB", municipalities='["London"]',
                    include_remote=False, languages='["English"]',
                    queries='["utvecklare"]'):
    """An onboarded profile row (the wizard output) plus its user."""
    from app.models import Profile, User

    uid = uuid.uuid4()
    email = f"reg3-{uid.hex[:10]}@test.example"
    db.add(User(id=uid, email=email, hashed_password="test-only"))
    db.flush()
    db.add(Profile(
        is_active=1, user_id=uid, full_name="Reg Three",
        cv_file_name="cv.pdf", cv_text="developer python",
        country=country, municipalities=municipalities,
        include_remote=1 if include_remote else 0,
        search_queries=queries, languages=languages,
    ))
    db.commit()
    return uid, email


def _job_row(db, *, source="manual", remote=0, location=None, title="Dev",
             description="A real role with a real description.",
             company="Acme", creator=None):
    """A stored job posting — the production ingest shape (dedupe key
    computed at write time, exactly as pipeline.py and POST /jobs/ do) —
    plus its manual_job_creators row when `creator` is given."""
    from app.core.dedupe import dedupe_key_for
    from app.models import JobPosting, ManualJobCreator

    j = JobPosting(
        source=source, source_id=str(uuid.uuid4())[:8], title=title,
        company=company, url=f"https://x/{uuid.uuid4().hex[:6]}",
        status="new", remote=remote, location=location,
        description=description,
        dedupe_key=dedupe_key_for(title, company, location),
    )
    db.add(j)
    db.flush()
    if creator is not None:
        db.add(ManualJobCreator(job_posting_id=j.id, user_id=creator))
    db.commit()
    return j


def _fake_ai(monkeypatch, score=80):
    """A scripted AI service that records every job it is asked about
    (test_scope_gates' helper: distinct titles = evaluation slots)."""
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


def _no_creator_leak(node, uid_strings, where):
    """No key names a creator and no value is a user id — recursively."""
    if isinstance(node, dict):
        for key, value in node.items():
            assert not any(
                mark in key.lower()
                for mark in ("creator", "created_by", "user")
            ), f"{where}: the jobs payload carries a creator-shaped field {key!r}"
            _no_creator_leak(value, uid_strings, where)
    elif isinstance(node, list):
        for value in node:
            _no_creator_leak(value, uid_strings, where)
    elif isinstance(node, str):
        assert node not in uid_strings, (
            f"{where}: the jobs payload exposes a user id ({node})"
        )


# ---------------------------------------------------------------- AC-1


def _script_directory():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))


def _reg3_script():
    """The one script whose FILE NAME carries '_reg3_'."""
    script = _script_directory()
    found = [
        rev for rev in script.walk_revisions()
        if REG3_FILE_MARK in Path(rev.path).name
    ]
    assert len(found) == 1, (
        f"expected exactly one migration file named *{REG3_FILE_MARK}*, "
        f"found {[Path(r.path).name for r in found]}"
    )
    return script, found[0]


def _sqlite_cfg(url):
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _check_creator_table(eng):
    """The manual_job_creators shape, after an upgrade that created it."""
    from sqlalchemy import text as sa_text

    insp = sa_inspect(eng)
    assert "manual_job_creators" in insp.get_table_names(), (
        "manual_job_creators does not exist after the upgrade"
    )

    # primary key: job_posting_id (one creator per manual posting)
    assert insp.get_pk_constraint("manual_job_creators")["constrained_columns"] == [
        "job_posting_id"
    ], insp.get_pk_constraint("manual_job_creators")

    # both foreign keys, with their ON DELETE actions
    fks = {
        fk["constrained_columns"][0]: (
            fk["referred_table"],
            fk["referred_columns"],
            (fk.get("options") or {}).get("ondelete"),
        )
        for fk in insp.get_foreign_keys("manual_job_creators")
    }
    assert fks == {
        "job_posting_id": ("job_postings", ["id"], "CASCADE"),
        "user_id": ("users", ["id"], None),
    }, (
        f"manual_job_creators foreign keys are {fks} — job_posting_id must "
        "CASCADE with its job, user_id must carry NO ON DELETE action (the "
        "erasure convention: the users row is tombstoned, never deleted)"
    )

    # ...and the rendered DDL agrees with the reflection (belt: SQLite
    # ON DELETE reflection has no second home to pin it in)
    with eng.connect() as conn:
        ddl = conn.execute(
            sa_text("SELECT sql FROM sqlite_master WHERE name = 'manual_job_creators'")
        ).scalar()
    job_fk = [ln for ln in ddl.splitlines() if "FOREIGN KEY(job_posting_id)" in ln]
    user_fk = [ln for ln in ddl.splitlines() if "FOREIGN KEY(user_id)" in ln]
    assert job_fk and "ON DELETE CASCADE" in job_fk[0], ddl
    assert user_fk and "ON DELETE" not in user_fk[0], ddl

    # user_id is indexed (the per-user provenance lookup)
    assert any(
        idx["column_names"] == ["user_id"]
        for idx in insp.get_indexes("manual_job_creators")
    ), insp.get_indexes("manual_job_creators")

    # user_id carries the users.id type
    columns = {
        c["name"]: str(c["type"])
        for c in insp.get_columns("manual_job_creators")
    }
    users_id = {
        c["name"]: str(c["type"]) for c in insp.get_columns("users")
    }["id"]
    assert set(columns) == {"job_posting_id", "user_id"}, columns
    assert columns["user_id"] == users_id, (
        f"user_id is {columns['user_id']}, users.id is {users_id}"
    )


def test_ac_1(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from alembic import command
    from app.models import JobPosting
    from app.models import ManualJobCreator as Model

    script, reg3 = _reg3_script()
    # one head, and the _reg3_ migration sits on its lineage: forking it
    # off an older revision would leave a second head behind
    heads = script.get_heads()
    assert len(heads) == 1, f"the revision graph has {len(heads)} heads"
    lineage = {rev.revision for rev in script.walk_revisions()}
    assert reg3.revision in lineage, (
        "the _reg3_ migration is not on the head's lineage — upgrading to "
        "head would never create manual_job_creators"
    )

    # The explicit downgrade target, read from the script directory. Never
    # a relative '-1': a later migration stacked on top of this one would
    # make '-1' pop THAT one instead (the trap test_pipeline_concurrency
    # documents at its own downgrade).
    target = reg3.down_revision
    assert isinstance(target, str) and target, (
        "the _reg3_ migration has no down_revision to downgrade to"
    )

    # The model is declared in app/models/job.py and re-exported by the
    # package (so every `from app.models import ...` finds it).
    from app.models.job import ManualJobCreator as Declared

    assert Model is Declared
    assert Model.__tablename__ == "manual_job_creators"

    # ---- database A: upgrade → shape → downgrade → gone --------------
    url_a = f"sqlite:///{tmp_path / 'reg3_downgrade.db'}"
    cfg_a = _sqlite_cfg(url_a)
    command.upgrade(cfg_a, target)
    eng_a = create_engine(url_a)
    try:
        # a manual job that already exists at this revision: it must NOT
        # gain a creator row (there is no reliable source — no backfill)
        with Session(eng_a) as session:
            session.add(JobPosting(
                source="manual", source_id="legacy-1", title="Legacy paste",
                url="https://x/legacy", status="new",
                description="A real role with a real description.",
            ))
            session.commit()

        command.upgrade(cfg_a, "head")
        _check_creator_table(eng_a)

        with Session(eng_a) as session:
            backfilled = session.query(Model).count()
        assert backfilled == 0, (
            f"{backfilled} manual_job_creators rows were backfilled — "
            "existing jobs have no creator row by design"
        )

        command.downgrade(cfg_a, target)
        assert "manual_job_creators" not in sa_inspect(eng_a).get_table_names(), (
            "downgrade left manual_job_creators behind"
        )
    finally:
        eng_a.dispose()

    # ---- database B: a fresh throwaway file, straight to head ---------
    url_b = f"sqlite:///{tmp_path / 'reg3_upgrade.db'}"
    command.upgrade(_sqlite_cfg(url_b), "head")
    eng_b = create_engine(url_b)
    try:
        _check_creator_table(eng_b)

        # job_postings gains no column pointing at a user
        insp = sa_inspect(eng_b)
        job_fks = insp.get_foreign_keys("job_postings")
        assert not [fk for fk in job_fks if fk["referred_table"] == "users"], (
            "job_postings grew a foreign key to users — provenance lives in "
            "manual_job_creators, never on the shared pool's row"
        )
        job_columns = [c["name"] for c in insp.get_columns("job_postings")]
        assert not [
            c for c in job_columns
            if "user" in c or "creator" in c or c == "created_by"
        ], f"job_postings grew a user-shaped column: {job_columns}"
    finally:
        eng_b.dispose()

    # the table is a user-owned table for the RLS layer
    from app.core import rls_sql

    assert "manual_job_creators" in rls_sql.USER_TABLES, (
        "manual_job_creators is not in rls_sql.USER_TABLES — it carries no "
        "own_rows policy and no request-session grants"
    )
    assert "manual_job_creators" not in rls_sql.SHARED_READ_TABLES
    assert "manual_job_creators" not in rls_sql.LOCKED_SERVICE_TABLES

    # still exactly one head after all of that
    assert len(_script_directory().get_heads()) == 1


# ---------------------------------------------------------------- AC-2


def test_ac_2(client, db):
    from sqlalchemy import text as sa_text

    from app.models import JobPosting, ManualJobCreator
    from tests.auth_helpers import auth_client

    (uid_a, email_a) = _onboarded_user(db)
    (uid_b, email_b) = _onboarded_user(db)
    uid_strings = {str(uid_a), str(uid_b)}

    auth_client(client, email_a)
    r = client.post("/api/v1/jobs/", json={
        "title": "Pasted from a board we do not scrape",
        "company": "Farside Labs",
        "location": None,
        "url": "https://example.com/job/1",
        "description": "A real role with a real description.",
    })
    assert r.status_code == 201, f"{r.status_code}: {r.text[:300]}"
    created = r.json()
    job_id = created["id"]

    # the creator row exists and names the CALLER
    row = (
        db.query(ManualJobCreator)
        .filter(ManualJobCreator.job_posting_id == job_id)
        .one()
    )
    assert row.user_id == uid_a

    # who created a job is never exposed — POST response, list, detail,
    # as the creator and as another user
    _no_creator_leak(created, uid_strings, "POST /api/v1/jobs/")
    auth_client(client, email_b)
    for path in ("/api/v1/jobs/", f"/api/v1/jobs/{job_id}"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path}: {resp.status_code}"
        _no_creator_leak(resp.json(), uid_strings, f"GET {path} as user B")

    # scraped jobs get no creator row
    _job_row(db, source="arbeitnow", title="Scraped role",
             location="London, UK")
    assert db.query(ManualJobCreator).count() == 1, (
        "a scraped job_postings row gained a manual_job_creators row"
    )

    # ---- one commit: a failed creator write must take the job with it -
    from app.core.database import RequestSessionLocal

    def refuse_creator_write(session, flush_context, instances):
        if any(isinstance(obj, ManualJobCreator) for obj in session.new):
            raise _CreatorWriteFailure("manual_job_creators write refused")

    jobs_before = db.query(JobPosting).count()
    creators_before = db.query(ManualJobCreator).count()
    event.listen(RequestSessionLocal, "before_flush", refuse_creator_write)
    try:
        with pytest.raises(_CreatorWriteFailure):
            client.post("/api/v1/jobs/", json={
                "title": "This job must not survive its creator row",
                "company": "Farside Labs",
                "url": "https://example.com/job/2",
                "description": "A real role with a real description.",
            })
    finally:
        event.remove(RequestSessionLocal, "before_flush", refuse_creator_write)

    db.rollback()
    db.expire_all()
    assert db.query(JobPosting).count() == jobs_before, (
        "job_postings gained a row whose manual_job_creators write failed — "
        "the job and its creator row are not in one commit"
    )
    assert db.query(ManualJobCreator).count() == creators_before

    # ---- Postgres only: the RLS layer guards the Data API path --------
    # The dialect check is the one tests/test_rls.py gates its whole
    # module on (same condition, same reason: "RLS is Postgres-only —
    # the migration and listener no-op on SQLite"). Here it guards a
    # block instead of the test, so everything above — the one-commit
    # and no-leak proofs — still runs on the SQLite suite.
    if engine.dialect.name == "postgresql":
        with RequestSessionLocal() as session:
            session.info["rls_sub"] = uid_b
            others = session.execute(
                sa_text("SELECT count(*) FROM manual_job_creators")
            ).scalar()
            sees_job = session.execute(
                sa_text("SELECT count(*) FROM job_postings WHERE id = :j"),
                {"j": job_id},
            ).scalar()
        assert others == 0, (
            "user B's request session read another user's "
            "manual_job_creators rows through the Data API path"
        )
        assert sees_job == 1, (
            "the shared pool's visibility changed — user B must still see "
            "the job itself in job_postings"
        )
        with RequestSessionLocal() as session:
            session.info["rls_sub"] = uid_a
            own = session.execute(
                sa_text("SELECT count(*) FROM manual_job_creators")
            ).scalar()
        assert own == 1, "the creator's own request session lost its row"


# ---------------------------------------------------------------- AC-3


def test_ac_3(db, monkeypatch):
    from app.models import MatchResult, Profile
    from app.services import matcher_service

    # A unique scope fingerprint per run (the search-queries half of the
    # context): no other test's feed-cache entry can answer for this one.
    # A and B share ONE strictly-local scope — the cache-key proof needs
    # two users whose scope fingerprint, pool version and hour bucket all
    # agree, so only the user id can separate their feeds.
    tag = uuid.uuid4().hex[:8]
    (uid_a, _email_a) = _onboarded_user(db, queries=f'["reg3-{tag}"]')
    (uid_b, _email_b) = _onboarded_user(db, queries=f'["reg3-{tag}"]')

    profile_a = db.query(Profile).filter(Profile.user_id == uid_a).one()
    profile_b = db.query(Profile).filter(Profile.user_id == uid_b).one()

    # A job A already matched (in scope by location) — the anchor the
    # dedupe gate collapses A's blank-location copy against.
    origin = _job_row(db, source="arbeitnow", location="London, UK",
                      title="Platform Engineer", company="Acme")
    db.add(MatchResult(user_id=uid_a, job_id=origin.id, score=80,
                       tier="good_match"))
    db.commit()

    a_blank = _job_row(db, creator=uid_a, location=None,
                       title="Blank Manual Role", company="Farside Labs")
    a_foreign = _job_row(db, creator=uid_a, location="Paris, France",
                         title="Foreign City Manual Role", company="Otherworks")
    # every manual job created before the migration: no creator row
    legacy_blank = _job_row(db, creator=None, location=None,
                            title="Legacy Manual Role", company="Oldco")
    # a manual job whose location already fits B's scope
    london = _job_row(db, creator=uid_a, location="London, UK",
                      title="London Manual Role", company="Riverside")
    # A's own manual job in a language A does not speak ("entwickler" is
    # a decisive strong marker; A's languages are ["English"])
    german = _job_row(db, creator=uid_a, location=None, title="Entwickler",
                      company="Berlin Werk",
                      description="Sie werden Fachinformatiker und wir "
                                  "suchen Entwickler mit Erfahrung für "
                                  "eine neue Rolle in Berlin.")
    # A's own manual job, blank location, same title+company as the job A
    # already matched — the dedupe gate must still collapse it
    dupe_blank = _job_row(db, creator=uid_a, location=None,
                          title="Platform Engineer", company="Acme")

    # ---- A's run -----------------------------------------------------
    ai_a = _fake_ai(monkeypatch)
    matcher_service.run_matching(db, profile=profile_a, user_id=uid_a)

    assert sorted(ai_a["jobs"]) == [
        "Blank Manual Role", "Foreign City Manual Role", "London Manual Role",
    ], (
        f"the creator's own manual jobs did not reach their AI window: "
        f"{ai_a['jobs']} — REG3 is the blank/foreign-location paste being "
        "skipped for the very user who created it"
    )
    for job, label in ((a_blank, "blank"), (a_foreign, "foreign city"),
                       (london, "in-scope")):
        kept = (
            db.query(MatchResult)
            .filter(MatchResult.user_id == uid_a, MatchResult.job_id == job.id)
            .one()
        )
        assert kept.decision is None and kept.score == 80, label

    # the dedupe gate still applies to the creator's exempt manual job
    dupe_row = (
        db.query(MatchResult)
        .filter(MatchResult.user_id == uid_a, MatchResult.job_id == dupe_blank.id)
        .one()
    )
    assert dupe_row.dismissed_reason == "duplicate", (
        "the exemption bypassed the dedupe gate — it must bypass the scope "
        "gate only"
    )

    # the language gate still applies to the creator's exempt manual job
    assert db.query(MatchResult).filter(
        MatchResult.user_id == uid_a, MatchResult.job_id == german.id
    ).count() == 0, "the exemption bypassed the language gate"

    # a manual job with no creator row is gated exactly as today
    assert db.query(MatchResult).filter(
        MatchResult.user_id == uid_a, MatchResult.job_id == legacy_blank.id
    ).count() == 0, (
        "a manual job with no manual_job_creators row was exempted for A"
    )

    # ---- B's run -----------------------------------------------------
    ai_b = _fake_ai(monkeypatch)
    matcher_service.run_matching(db, profile=profile_b, user_id=uid_b)

    assert sorted(ai_b["jobs"]) == [
        "London Manual Role", "Platform Engineer",
    ], (
        f"user B's AI window held another user's out-of-scope manual jobs: "
        f"{ai_b['jobs']} — the exemption must be keyed on provenance, never "
        "on source='manual'"
    )
    for job in (a_blank, a_foreign, legacy_blank, german, dupe_blank):
        assert db.query(MatchResult).filter(
            MatchResult.user_id == uid_b, MatchResult.job_id == job.id
        ).count() == 0, (
            f"job {job.id} left a row for B — an out-of-scope job is a "
            "per-run skip, never a dismissal"
        )
    assert db.query(MatchResult).filter(
        MatchResult.user_id == uid_b, MatchResult.job_id == london.id
    ).count() == 1, "a manual job whose location fits B's scope must reach B"

    # ---- the Hunted counts, A before B, same pool version and hour ----
    from app.crud import get_stats

    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        stats_a = get_stats(db, user_id=uid_a)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    stats_b = get_stats(db, user_id=uid_b)

    # 2026-09-11 egress incident: the pool scan must stay a slim column
    # load — no statement get_stats emits may select the description
    assert statements, "no SQL was captured for get_stats"
    assert not [s for s in statements if "job_postings.description" in s], (
        "get_stats selected job_postings.description — the pool scan must "
        "never hydrate descriptions"
    )

    # A's feed: the two exempt pastes, their German sibling, the blank
    # duplicate, and the two London rows. B's feed: the London rows only.
    # Same scope fingerprint, same pool version, same hour bucket — a
    # cache key without the user id would serve A's 6 to B.
    assert stats_a["jobs_total"] == 6, stats_a
    assert stats_b["jobs_total"] == 2, stats_b
    assert stats_b["jobs_total"] != stats_a["jobs_total"], (
        "B was served A's Hunted count — the feed cache key does not "
        "separate two users who share one scope"
    )

    # ---- the exemption lives in ONE place, and it is documented -------
    from app.services.pipeline import stored_job_in_user_scope

    doc = stored_job_in_user_scope.__doc__ or ""
    assert "NOT safe until" not in doc, (
        "stored_job_in_user_scope still carries the pre-REG3 warning"
    )
    assert "manual_job_creators" in doc

    review = REVIEW_DOC.read_text()
    section_iv5 = review.split("## IV.5", 1)[1].split("## IV.6", 1)[0]
    assert "REG3 — FIXED" in section_iv5, (
        "the review tracker's section IV.5 does not record REG3 as fixed"
    )


# ---------------------------------------------------------------- AC-4


def test_ac_4(client, db, monkeypatch):
    from app.models import JobPosting, ManualJobCreator, MatchResult, Profile
    from app.services import matcher_service
    from tests.auth_helpers import mint_token

    (uid_a, email_a) = _onboarded_user(db)
    (uid_b, _email_b) = _onboarded_user(db)
    (uid_c, email_c) = _onboarded_user(db)

    job_a = _job_row(db, creator=uid_a, location=None, title="A paste")
    job_b = _job_row(db, creator=uid_b, location=None, title="B paste")
    job_c1 = _job_row(db, creator=uid_c, location=None, title="C paste one")
    job_c2 = _job_row(db, creator=uid_c, location=None, title="C paste two")

    # ---- the erasure route takes the creator rows, leaves the jobs ----
    # (conftest's autouse stub makes supabase_admin.delete_user succeed;
    # the profiles carry no CV file, so storage is never reached — the
    # same hermetic shape the existing erasure tests run under)
    client.headers.update({"Authorization": f"Bearer {mint_token(uid_a, email_a)}"})
    r = client.delete("/api/v1/account/delete")
    assert r.status_code == 200, f"{r.status_code}: {r.text[:300]}"
    client.headers.pop("Authorization", None)

    db.expire_all()
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == uid_a).count() == 0, (
        "the erased user's manual_job_creators rows survived erasure"
    )
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == uid_b).count() == 1, (
        "erasing user A touched user B's creator rows"
    )
    assert db.query(JobPosting).filter(
        JobPosting.id.in_([job_a.id, job_b.id])
    ).count() == 2, "the job rows themselves must stay in the shared pool"
    assert db.query(Profile).filter(Profile.user_id == uid_a).count() == 0, (
        "the erased user's profile survived"
    )

    # after erasure no user is exempted for those jobs: B's own paste
    # still reaches B, A's does not
    ai_b = _fake_ai(monkeypatch)
    matcher_service.run_matching(
        db, profile=db.query(Profile).filter(Profile.user_id == uid_b).one(),
        user_id=uid_b)
    assert ai_b["jobs"] == ["B paste"], (
        f"after A's erasure, B's window held A's manual jobs: {ai_b['jobs']}"
    )
    assert db.query(MatchResult).filter(
        MatchResult.user_id == uid_b, MatchResult.job_id == job_a.id
    ).count() == 0

    # ---- a failed erasure that rolls back leaves the creator rows -----
    def explode(conn, cursor, statement, parameters, context, executemany):
        # fires AFTER the manual_job_creators delete (applications die
        # later in the same children-first transaction), so the rollback
        # this failure forces must restore C's creator rows too
        if statement.startswith("DELETE FROM applications"):
            raise _ErasureCascadeFailure("simulated mid-cascade erasure failure")

    event.listen(engine, "before_cursor_execute", explode)
    try:
        client.headers.update(
            {"Authorization": f"Bearer {mint_token(uid_c, email_c)}"})
        with pytest.raises(_ErasureCascadeFailure):
            client.delete("/api/v1/account/delete")
    finally:
        event.remove(engine, "before_cursor_execute", explode)
        client.headers.pop("Authorization", None)

    db.rollback()
    db.expire_all()
    assert db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == uid_c).count() == 2, (
        "a rolled-back erasure destroyed user C's creator rows"
    )
    assert db.query(JobPosting).filter(
        JobPosting.id.in_([job_c1.id, job_c2.id])
    ).count() == 2
    assert db.query(Profile).filter(Profile.user_id == uid_c).count() == 1, (
        "the rolled-back erasure lost C's profile too"
    )

    # ---- job_postings' grants stay exactly as today -------------------
    # authenticated reads the shared pool and may INSERT into it (manual
    # create) — never UPDATE or DELETE. The bulk write grant covers
    # ALL_RLS_TABLES (user tables + users), which job_postings is not in.
    import inspect as _inspect

    from app.core import rls_sql

    source = _inspect.getsource(rls_sql)
    assert "GRANT INSERT ON job_postings TO authenticated" in source, (
        "the one shared-pool write a route makes lost its INSERT grant"
    )
    assert "job_postings" in rls_sql.SHARED_READ_TABLES, (
        "job_postings lost its shared-read SELECT path"
    )
    offending = [
        line for line in source.splitlines()
        if "job_postings" in line and "GRANT" in line
        and any(word in line for word in ("UPDATE", "DELETE", "TRUNCATE"))
    ]
    assert not offending, (
        f"rls_sql grants more than SELECT+INSERT on job_postings: {offending}"
    )
