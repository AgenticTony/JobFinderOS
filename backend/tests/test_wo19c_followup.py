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


# ── PR #201 review, round 1 ─────────────────────────────────────────────
# Nine findings against the follow-up above, all reproduced on its head.
# "Main" is the #200 detector. The first three are REGRESSIONS — real
# requirements main detected that the follow-up lost; the rest are false
# flags main never raised. Every row is an invented sentence.

#: (description, expected required_languages names, in order) — what main
#: detected, unchanged
_REVIEW_REGRESSION_ROWS = [
    # the tail guard was too narrow for the fluency adjectives
    ("Native English speaker with experience in sales.", ["English"]),
    ("We are looking for a fluent Swedish speaker.", ["Swedish"]),
    ("Fluent English speakers wanted.", ["English"]),
    ("Excellent Swedish writing skills.", ["Swedish"]),
    ("Professional English level.", ["English"]),
    ("Flytande svenska muntligt och skriftligt.", ["Swedish"]),
    ("Fluent English/Swedish.", ["English", "Swedish"]),
    ("Flytande svenska & engelska.", ["Swedish", "English"]),
    ("<strong>Fluent in German</strong>", ["German"]),
    # a document requirement beside the language cost the language
    ("Krav: körkort och flytande svenska.", ["Swedish"]),
    ("Fluent Swedish and a valid driving licence are required.", ["Swedish"]),
    ("You need a driver's license and fluent Swedish.", ["Swedish"]),
    # a requirement word may reach across a comma into a bare list item
    ("Krav: Python, svenska.", ["Swedish"]),
    ("Requires Python, Swedish.", ["Swedish"]),
    ("Krav: Java, svenska och engelska.", ["Swedish", "English"]),
]

#: a review row whose answer is neither the bare language nor empty
_REVIEW_PARTIAL_ROWS = [
    # nothing is inherited across a comma into a statement of its own
    ("You must speak English, Swedish is a plus.", ["English"]),
]

#: descriptions that state NO language requirement
_REVIEW_NOT_REQUIRED = [
    # either/or lists of three
    "You must speak Swedish, German or English.",
    "Required: Swedish, German or English.",
    "Du talar svenska, engelska eller tyska.",
    # optional skills
    "Knowledge of Swedish is a plus.",
    "Svenska som modersmål är meriterande.",
    "Svenska som modersmål behövs inte.",
    # a skill frame landed on an adjective: the noun after the name is
    # the thing required (law, standards), or the employer's own field
    "Knowledge of Swedish law is a must.",
    "You must understand German engineering standards.",
    "You should understand Swedish customers.",
    # speech verbs in the employer's voice
    "Vi talar svenska på kontoret.",
    "Vi skriver svenska artiklar om teknik.",
    "Du kommer att tala med svenska kunder dagligen.",
    # a requirement word after the name that belongs to something else
    # (the office, the team), or that is negated
    "Our Swedish office must be on-site.",
    "Your manager must approve; the Swedish team must sign off.",
    "Swedish must not be a barrier.",
]


@pytest.mark.parametrize("description, expected", _REVIEW_REGRESSION_ROWS)
def test_review_regression(description, expected):
    """A requirement the first version detected is detected again — exactly
    that language (those languages), nothing more."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == expected


@pytest.mark.parametrize("description, expected", _REVIEW_PARTIAL_ROWS)
def test_review_partial(description, expected):
    """A comma segment that makes a statement of its own never inherits the
    previous segment's requirement: only the language that segment itself
    states comes back."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == expected


@pytest.mark.parametrize(
    "description", _REVIEW_NOT_REQUIRED,
    ids=[f"not-required[{d}]" for d in _REVIEW_NOT_REQUIRED])
def test_review_not_required(description):
    """Wording the first version left alone raises no flag: an either/or
    list (of any length), an optional skill, an adjective on a thing that
    is not the language skill, the employer's own language use, and a
    requirement word that belongs to something else (the office, the
    team) or is negated."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == []


# ── PR #201 review, round 1 — the fix attacked ──────────────────────────
# Sentences written to break the fix above, not listed in the review.
# Each one was wrong at some point while the fix was being built (on the
# review's head, or on an intermediate version of the fix): they pin the
# shared rules so a narrower patch cannot pass the rows above and lose
# these. All invented.

#: (description, expected required_languages names, in order)
_ATTACK_REQUIRED_ROWS = [
    # the list continues through items that are not languages
    ("Krav: Python, SQL, svenska.", ["Swedish"]),
    # a fluency adverb / a skill noun after the name is still the skill
    ("You must speak Swedish fluently.", ["Swedish"]),
    ("You must understand Swedish well enough to read legal texts.",
     ["Swedish"]),
    ("Swedish mother tongue is required.", ["Swedish"]),
    ("Excellent English grammar.", ["English"]),
    # a conjunction / an adverbial after the name is still the skill
    ("You must speak Swedish when talking to customers.", ["Swedish"]),
    ("Du talar svenska varje dag.", ["Swedish"]),
    ("Du behärskar svenska bra.", ["Swedish"]),
    # the modal after the name, about the language itself
    ("English must be your first language.", ["English"]),
    # a list that opens on the far side of the comma inherits
    ("Fluent German, Italian and Dutch are essential.",
     ["German", "Italian", "Dutch"]),
    ("You must speak English, Swedish.", ["English", "Swedish"]),
    # a closing tag is nothing following the name
    ("<strong>Professional English</strong> is a must.", ["English"]),
    ("<li>Required: German</li>", ["German"]),
    # so are an ampersand and a slash between names
    ("Professional English & German.", ["English", "German"]),
    ("Professional English/Swedish.", ["English", "Swedish"]),
    # the fluency adjectives carry no guard: a malformed ad that starts
    # its next sentence without punctuation still gets its requirement
    ("You are fluent in Italian Experience with support systems helps",
     ["Italian"]),
    ("Du har flytande svenska Vi arbetar i små team", ["Swedish"]),
]

#: (description, expected required_languages names, in order)
_ATTACK_PARTIAL_ROWS = [
    # an optional skill beside a required one
    ("Fluent Swedish is an advantage, but English is required.",
     ["English"]),
    # a statement of its own across the comma inherits nothing
    ("You must speak English, Swedish customers are based in Berlin.",
     ["English"]),
]

#: descriptions that state NO language requirement
_ATTACK_NOT_REQUIRED = [
    # Swedish puts the subject after the verb when a sentence opens on
    # an adverbial
    "Hos oss talar vi svenska och engelska.",
    "På kontoret pratar vi svenska.",
    "Ni talar svenska på kontoret.",
    # the list item the frame lands on is part of the either/or
    "Fluent Swedish, English or German are required.",
    "Krav: svenska, engelska eller tyska.",
    # a plus for the last name is a plus for the whole list
    "Fluent German, Italian and Dutch is a plus.",
    "Flytande svenska är en fördel.",
    "Knowledge of Swedish is helpful.",
    # the adjective sits on a thing, in any of the guarded frames
    "Knowledge of Spanish tax law.",
    "You should understand Swedish customers very well.",
    "<strong>Professional English</strong> bakery",
    "Du kommer att skriva svenska rapporter.",
    "Vi kommunicerar på engelska och svenska.",
    "Vi skriver på engelska i bloggen.",
    # a document requirement reached through the requirement word before
    "Krav: Swedish driving licence.",
    "Requires a Swedish driver's license.",
]


@pytest.mark.parametrize("description, expected",
                         _ATTACK_REQUIRED_ROWS + _ATTACK_PARTIAL_ROWS)
def test_review_attack_required(description, expected):
    """A requirement phrasing built to break the fix returns exactly the
    languages it requires."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == expected


@pytest.mark.parametrize(
    "description", _ATTACK_NOT_REQUIRED,
    ids=[f"not-required[{d}]" for d in _ATTACK_NOT_REQUIRED])
def test_review_attack_not_required(description):
    """A non-requirement phrasing built to break the fix flags nothing."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == []


# ── PR #201 review, round 1 — hostile input ─────────────────────────────
# The detector runs when matches are READ, on text that has no length
# limit and that a user can paste into a manual job.

#: (description, expected required_languages names) — the two shapes
#: that were QUADRATIC while the fix above was being built
_HOSTILE_ROWS = [
    # a '<' that no '>' closes, after every name: the tag skip
    ("Knowledge of Swedish <a " * 20000, []),
    # one bare either/or list of 20,000 names (nothing but a connector
    # between them, so they are ONE list): the list poisoning
    (" or ".join(["Swedish"] * 20000), []),
]


@pytest.mark.parametrize("description, expected", _HOSTILE_ROWS)
def test_review_linear_on_hostile_input(description, expected):
    """Linear on hostile input, measured not argued (the address
    scrubber's rule): each ~200,000-character pattern completes well
    under its budget. Both budgets were red before the fixes that shaped
    them — 7.6 s (an unbounded tag body) and 3.2 s (the list re-added
    once per pair) on the build machine. The verdict is pinned too:
    neither description states a requirement."""
    import time

    from app.services.language_requirement import required_languages

    budget = 2.5
    assert len(description) >= 150_000
    t0 = time.perf_counter()
    found = [name for name, _sentence in required_languages(description)]
    elapsed = time.perf_counter() - t0
    assert elapsed < budget, (
        f"the detector took {elapsed:.3f}s on {len(description)} "
        f"characters (budget {budget}s) — it is not linear")
    assert found == expected


# ── PR #201 review, round 2 ─────────────────────────────────────────────
# Six problems the round-1 fix introduced or left, all reproduced on its
# commit. Every row is an invented sentence.

#: (description, expected required_languages names, in order)
_ROUND2_REQUIRED_ROWS = [
    # an optional marker reached back over a required language
    ("Svenska krävs och engelska är meriterande.", ["Swedish"]),
    ("Flytande svenska krävs och engelska är ett plus.", ["Swedish"]),
    ("Fluent Swedish required and English is preferred.", ["Swedish"]),
    ("Fluent Swedish and relevant experience is preferred.", ["Swedish"]),
    # a requirement word beside the name carries no tail guard
    ("Svenska språket krävs.", ["Swedish"]),
    ("Krav: svenska C1.", ["Swedish"]),
    ("Swedish B2 level required.", ["Swedish"]),
    ("Du behärskar svenska språket.", ["Swedish"]),
    ("Du behärskar svenska mycket bra.", ["Swedish"]),
    ("Swedish strictly required.", ["Swedish"]),
    ("Kräver goda svenska språkkunskaper.", ["Swedish"]),
    ("Swedish native speaker required.", ["Swedish"]),
    # an 'or' takes the bare-comma list behind it, not a name joined by
    # 'and'
    ("Fluent English and Swedish or Norwegian is required.", ["English"]),
    ("Flytande engelska och svenska eller norska.", ["English"]),
    # the speech verb follows 'som': the applicant's own statement
    ("Vi söker dig som talar svenska.", ["Swedish"]),
    # an empty comma segment keeps its place
    ("Krav: Java,, svenska och engelska.", ["Swedish", "English"]),
]

#: descriptions that state NO language requirement
_ROUND2_NOT_REQUIRED = [
    # the nationality adjective sits on a document, alone or beside
    # another issuer
    "Requires a Swedish or EU driving licence.",
    "Requires Swedish/EU work permit.",
    "Krav: Swedish or EU passport.",
    "A valid Swedish or EU licence is required.",
    # a speech verb whose subject is someone else
    "Våra kunder talar svenska.",
    "Teamet talar svenska på kontoret.",
    "Vi talar och skriver svenska.",
]


@pytest.mark.parametrize("description, expected", _ROUND2_REQUIRED_ROWS)
def test_round_2_required(description, expected):
    """A requirement the round-1 fix lost is detected again — exactly that
    language."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == expected


@pytest.mark.parametrize(
    "description", _ROUND2_NOT_REQUIRED,
    ids=[f"not-required[{d}]" for d in _ROUND2_NOT_REQUIRED])
def test_round_2_not_required(description):
    """Wording the round-1 fix raised a flag for states no requirement."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == []


# ── PR #201 review, round 2 — decisions on the report ───────────────────
# Rows agreed with the review after the six above: each addition to the
# speech-verb rule, the one word added to the guard, and the rest of the
# round-1 comma finding. All invented.

#: (description, expected required_languages names, in order)
_ROUND2_AGREED_ROWS = [
    # a modal or 'du' verb before the speech verb
    ("Du ska kunna tala svenska.", ["Swedish"]),
    ("Du behöver tala svenska.", ["Swedish"]),
    ("Du förväntas tala svenska.", ["Swedish"]),
    # 'språket' after the name is still the language
    ("Du talar svenska språket flytande.", ["Swedish"]),
    # a negator in an earlier list item is about that item
    ("Krav: Python, no PHP, svenska.", ["Swedish"]),
    ("Krav: utan anmärkning, svenska.", ["Swedish"]),
    # a verb joined by 'och' speaks with the verb before it: the second
    # verb reaches the name when the first is too far from it
    ("Pratar och skriver obehindrat på tyska och franska.",
     ["German", "French"]),
    # no connector or requirement word between the name and an optional
    # marker that has no copula of its own
    ("Fluent Swedish required but German preferred.", ["Swedish"]),
    ("Svenska krävs men engelska meriterande.", ["Swedish"]),
    # a fluency adverb after the name, behind a speech verb
    ("Du talar svenska bra.", ["Swedish"]),
]

#: descriptions that state NO language requirement
_ROUND2_AGREED_NOT_REQUIRED = [
    # an alternative never hands its frame to the rest of its list
    "Knowledge of Swedish or Finnish and English.",
]


@pytest.mark.parametrize("description, expected", _ROUND2_AGREED_ROWS)
def test_round_2_agreed(description, expected):
    """A requirement phrasing agreed with the review returns exactly the
    languages it requires."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == expected


@pytest.mark.parametrize("description", _ROUND2_AGREED_NOT_REQUIRED)
def test_round_2_agreed_not_required(description):
    """Wording agreed with the review to state no requirement flags
    nothing."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == []


# ── PR #201 review, round 3 ────────────────────────────────────────────
# One finding after round 2, fixed on the owner's decision: a bare 'plus'
# between two names is the conjunction ("English plus Swedish"), and only
# 'plus' with its article ("a plus", "ett plus") is the optional marker.
# All invented.

#: (description, expected required_languages names, in order) — what the
#: first version detected, unchanged
_PLUS_REQUIRED_ROWS = [
    ("Fluent English plus Swedish required.", ["English", "Swedish"]),
    ("Krav: svenska plus engelska.", ["Swedish", "English"]),
    ("Flytande svenska plus B-körkort.", ["Swedish"]),
]

#: descriptions that state NO language requirement — 'plus' with its
#: article is still the optional marker
_PLUS_NOT_REQUIRED = [
    "Fluent Swedish is a strong plus.",
    "Flytande svenska är ett plus.",
]


@pytest.mark.parametrize("description, expected", _PLUS_REQUIRED_ROWS)
def test_round_3_plus_is_a_conjunction(description, expected):
    """A bare 'plus' joining names makes them ALL required, as in the
    first version."""
    from app.services.language_requirement import required_languages

    assert [name for name, _sentence in required_languages(description)] \
        == expected


@pytest.mark.parametrize(
    "description", _PLUS_NOT_REQUIRED,
    ids=[f"not-required[{d}]" for d in _PLUS_NOT_REQUIRED])
def test_round_3_plus_with_article_is_optional(description):
    """'plus' with its article — a word may sit between — still marks an
    optional skill."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == []
