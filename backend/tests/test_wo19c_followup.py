"""WO-19 part C follow-up — slice s1: detector precision and recall, one
profile read per request (PR #200 review U-1..U-3).

The first version of the required-language detector shipped in #200; the
review found it cancelled every language in a sentence when only one
clause was negated (U-1's precision half), missed common requirement
phrasings, and flagged wording that is not a language requirement at all
(U-3). These tests pin the follow-up contract:

- AC-2: a negation cancels only the requirement it is about, and an
  and-list split by commas is still one list.
- AC-3: common requirement phrasings the first version missed.
- AC-4: no false requirement flags — and a missed flag stays preferred
  to a false one, so either/or stays undetected for the new phrasings.
- AC-1: the caller's declared languages are read by a PUBLIC function in
  the service module, called by both API modules, reading the active
  profile exactly once per request on each of the three read surfaces.

Expected values are the literals the contract fixes — never recomputed
by the code under test.
"""

import pathlib
import uuid

import pytest

# ── AC-2 ────────────────────────────────────────────────────────────────
# A negation cancels only the requirement it is about, not every language
# in the sentence. One parametrised row per contract sentence.

#: (description, expected required_languages names, in order)
_AC2_ROWS = [
    # the negated clause is about experience, not about Swedish
    ("Fluent Swedish is required, no prior experience needed.",
     ["Swedish"]),
    # Swedish is the negated one; German stands
    ("Swedish is not required, but you must be fluent in German.",
     ["German"]),
    ("No Swedish needed, but fluent English is required.",
     ["English"]),
    ("Svenska är inget krav, men flytande engelska krävs.",
     ["English"]),
    # an and-list split by commas still counts as ONE list
    ("Fluent German, Italian and Dutch are required.",
     ["German", "Italian", "Dutch"]),
]


@pytest.mark.parametrize("description, expected", _AC2_ROWS)
def test_ac_2(description, expected):
    """required_languages returns exactly the language(s) the sentence
    actually requires — a negation kills its own clause only, and a
    comma-split and-list is still one list. The sentence quoted with each
    language stays the WHOLE sentence: a negated clause narrows the
    verdict, never the quote."""
    from app.services.language_requirement import required_languages

    found = required_languages(description)
    assert [name for name, _sentence in found] == expected
    # every row here is one sentence, so the quote is that sentence whole
    assert all(sentence == description for _name, sentence in found)


# ── AC-3 ────────────────────────────────────────────────────────────────
# Common requirement phrasings the first version missed.

#: (description, the one language it requires)
_AC3_ROWS = [
    ("You must speak Swedish.", "Swedish"),
    ("You must be able to communicate in Swedish.", "Swedish"),
    ("Knowledge of Swedish is a must.", "Swedish"),
    ("Required: German.", "German"),
    ("Svenska som modersmål.", "Swedish"),
    ("Du talar och skriver svenska obehindrat.", "Swedish"),
    ("Du uttrycker dig väl i tal och skrift på svenska.", "Swedish"),
    ("Excellent English communication skills.", "English"),
]


@pytest.mark.parametrize("description, expected", _AC3_ROWS)
def test_ac_3(description, expected):
    """Each common requirement phrasing returns exactly the named
    language (and nothing else)."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == [expected]


# ── AC-4 ────────────────────────────────────────────────────────────────
# No false requirement flags for wording that is not a language
# requirement (PR #200 review U-3). A missed flag is still preferred to
# a false one: either/or stays undetected for the new phrasings too.

#: descriptions that state NO language requirement
_AC4_NOT_REQUIRED = [
    "Swedish work permit required.",
    "Swedish driving licence required.",
    "A valid Swedish driver's license is required.",
    "Svenskt körkort krävs.",
    "We are a professional French bakery.",
    "Excellent German engineering culture.",
    "Native English-speaking customers.",
    "Our Swedish office requires on-site work.",
]

#: either/or requirements — undetected, by design
_AC4_EITHER_OR = [
    "Fluent German or English is required.",
    "You must speak German or English.",
    "Required: German or French.",
    "Knowledge of Swedish or Finnish is a must.",
    "Svenska eller engelska som modersmål.",
]


@pytest.mark.parametrize(
    "description",
    _AC4_NOT_REQUIRED + _AC4_EITHER_OR,
    ids=[f"not-required[{d}]" for d in _AC4_NOT_REQUIRED]
    + [f"either-or[{d}]" for d in _AC4_EITHER_OR],
)
def test_ac_4(description):
    """Wording that is not a language requirement flags nothing: a
    permit/licence is a document requirement, a nationality adjective
    describing the bakery/culture/office describes the EMPLOYER, and an
    either/or language list is never a false flag."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == []


# ── AC-1 ────────────────────────────────────────────────────────────────
# One profile read per request (PR #200 review U-1, U-2): the caller's
# declared languages come from a PUBLIC function in the service module,
# called by both API modules, reading the active profile exactly once
# per request on each read surface.

#: the three postings. The first carries the sentence the acceptance
#: text fixes for the non-null-note half of the fixture; the second has
#: no language requirement at all (its note must be null); the third
#: requires a language through one of AC-3's new phrasings.
_SWEDISH_JOB = (
    "We are hiring a backend developer for our platform team in Malmö. "
    "Fluent Swedish is required. "
    "You will build billing services in Python."
)
_PLAIN_JOB = (
    "We are hiring a backend developer. "
    "You will build billing services in Python and Go."
)
_GERMAN_JOB = (
    "We are hiring a support engineer. "
    "You must be able to communicate in German. "
    "Experience with ticketing systems is a plus."
)

#: (title, description) — the expected note is derived from THESE
#: literals, never from anything the code under test returns.
_POSTINGS = [
    ("Senior Backend Developer", _SWEDISH_JOB),
    ("Platform Engineer", _PLAIN_JOB),
    ("Support Engineer", _GERMAN_JOB),
]

#: the acceptance text's own example, pinned: an English-only profile
#: against the posting that says 'Fluent Swedish is required.'
_SWEDISH_NOTE = (
    'Requires Swedish ("Fluent Swedish is required.") '
    '— your profile lists: English.'
)

#: backend/app/api/v1/ — the two modules the contract names.
_API_DIR = pathlib.Path(__file__).resolve().parents[1] / "app" / "api" / "v1"


@pytest.fixture()
def db():
    """Per-file session fixture (same shape as test_scope_gates)."""
    from app.core.database import SessionLocal, engine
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


@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:  # lifespan runs init_db -> alembic head
        yield c


def _seed_user_with_languages(db, languages):
    from app.models import Profile, User

    uid = uuid.uuid4()
    email = f"wo19cf-{uid.hex[:10]}@test.example"
    db.add(User(id=uid, email=email, hashed_password="test-only"))
    db.flush()
    db.add(Profile(
        is_active=1, user_id=uid, full_name="Language Tester",
        cv_file_name="cv.pdf", cv_text="developer python",
        country="SE", municipality="Malmö", municipalities='["Malmö"]',
        search_queries='["utvecklare"]', languages=languages,
    ))
    db.commit()
    return uid, email


def _seed_jobs(db):
    from app.models import JobPosting

    jobs = []
    for title, description in _POSTINGS:
        job = JobPosting(
            source="manual", source_id=str(uuid.uuid4())[:8], title=title,
            company=f"co{uuid.uuid4().hex[:6]}", url=f"https://x/{uuid.uuid4().hex[:6]}",
            status="new", remote=0, location="Malmö, Sweden",
            description=description,
        )
        db.add(job)
        jobs.append(job)
    db.commit()
    return jobs


def _fake_ai(monkeypatch):
    """A scripted AI service, so matching scores every posting."""
    from app.services import matcher_service
    from app.services.ai_service import AIService

    svc = AIService.__new__(AIService)
    svc.model = "glm-test"
    svc.match_job = lambda profile_context, cv_text, job_description: {
        "score": 80, "reasoning": "ok", "recommendation": "apply",
        "confidence": "high", "matched_skills": ["Python"],
        "missing_skills": [], "transferable_skills": []}
    monkeypatch.setattr(matcher_service, "ai_service_available", lambda: True)
    monkeypatch.setattr(matcher_service, "get_ai_service", lambda: svc)


def _profile_read_spy(monkeypatch):
    """Count get_active_profile reads at the point the service module's
    public helper looks it up, delegating to the real thing."""
    from app.services import language_requirement

    real = language_requirement.get_active_profile
    calls = []

    def spy(db, *, user_id):
        calls.append(user_id)
        return real(db, user_id=user_id)

    monkeypatch.setattr(language_requirement, "get_active_profile", spy)
    return calls


def test_ac_1(db, client, monkeypatch):
    """The three read surfaces each read the caller's active profile
    exactly ONCE, through a public service-module function both API
    modules call, and every item's language_note is the note for THAT
    job's description against the profile's languages."""
    from app.models import MatchResult, Profile, User
    from app.services import matcher_service
    from app.services.language_requirement import (
        caller_languages,
        language_requirement_note,
    )
    from tests.auth_helpers import auth_client

    # -- the public helper lives in the service module, and both API
    #    modules call it (neither defines nor imports the old private one)
    for name in ("matches.py", "pipeline.py"):
        source = (_API_DIR / name).read_text(encoding="utf-8")
        assert "_caller_languages" not in source, (
            f"{name} must not define or import _caller_languages")
        assert "caller_languages" in source, (
            f"{name} must call the public language_requirement helper")
    service_source = (pathlib.Path(__file__).resolve().parents[1]
                      / "app" / "services" / "language_requirement.py"
                      ).read_text(encoding="utf-8")
    assert "def caller_languages(" in service_source, (
        "the caller's languages must be read by a public function in "
        "backend/app/services/language_requirement.py")

    uid, email = _seed_user_with_languages(db, '["English"]')
    jobs = _seed_jobs(db)
    profile = db.query(Profile).filter(Profile.user_id == uid).one()

    # the public helper itself returns the caller's declared languages
    user_row = db.query(User).filter(User.id == uid).one()
    assert caller_languages(db, user_row) == ["English"]

    _fake_ai(monkeypatch)
    summary = matcher_service.run_matching(
        db, limit=10, profile=profile, user_id=uid, max_seconds=60)
    assert summary["status"] == "completed", summary
    rows = db.query(MatchResult).filter(MatchResult.user_id == uid).all()
    assert len(rows) >= 2, "the fixture needs two or more matches"

    # expected note per match id, from the seeded literals + the profile
    description_by_job = {job.id: description
                          for job, (_t, description) in zip(jobs, _POSTINGS)}
    profile_languages = ["English"]
    expected_by_id = {
        row.id: language_requirement_note(
            description_by_job[row.job_id], profile_languages)
        for row in rows}
    # the fixture's non-null half: the Swedish-requiring posting
    swedish_row = next(r for r in rows
                       if r.job_id == jobs[0].id)
    assert expected_by_id[swedish_row.id] == _SWEDISH_NOTE
    assert any(note is not None for note in expected_by_id.values())

    auth_client(client, email)
    calls = _profile_read_spy(monkeypatch)

    # -- GET /api/v1/matches/
    listed = client.get("/api/v1/matches/")
    assert listed.status_code == 200, listed.text
    items = listed.json()
    assert len(items) >= 2
    assert calls == [uid], (
        f"GET /matches/ read the profile {len(calls)} times, expected once")
    for item in items:
        assert item["language_note"] == expected_by_id[item["id"]]

    # -- GET /api/v1/matches/{match_id}
    for row in rows:
        calls.clear()
        detail = client.get(f"/api/v1/matches/{row.id}")
        assert detail.status_code == 200, detail.text
        assert calls == [uid], (
            f"GET /matches/{row.id} read the profile {len(calls)} times, "
            "expected once")
        assert detail.json()["language_note"] == expected_by_id[row.id]

    # -- POST /api/v1/pipeline/run (two or more top_matches)
    monkeypatch.setattr(
        "app.api.v1.pipeline.run_pipeline",
        lambda **kw: {"scrape": [], "match": {"status": "completed",
                                              "jobs_considered": len(rows),
                                              "matches_created": len(rows)},
                      "top_matches": [row.id for row in rows]})
    calls.clear()
    hunt = client.post("/api/v1/pipeline/run", json={})
    assert hunt.status_code == 200, hunt.text
    top = hunt.json()["top_matches"]
    assert len(top) >= 2
    assert calls == [uid], (
        f"POST /pipeline/run read the profile {len(calls)} times, "
        "expected once")
    for item in top:
        assert item["language_note"] == expected_by_id[item["id"]]
