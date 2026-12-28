"""WO-19 part C — flag a posting that requires a language the user has
not declared (slice s1).

``passes_language_filter`` (language_filter.py) tests the language an ad
is WRITTEN in; this slice adds the missing half — the languages an ad
REQUIRES as a job condition. A posting written in English that requires
"fluent Swedish" passes the written-in filter clean for an English-only
user, which is the exact miss the WO names (gap 3). Owner decisions that
shape the slice: an undeclared required language is FLAGGED, never
dropped (supersedes the FAIL row in the WO's design C.2); a declared
required language passes whatever level is asked (profiles.languages
holds names only); the verdict is computed when matches are READ, never
stored, never fed to the AI or the cheap gates.
"""

import uuid

import pytest

# ── AC-1 ────────────────────────────────────────────────────────────────
# One parametrised row per contract sentence. Expected value is the
# literal the spec fixes (stored spelling + the requiring sentence) —
# never recomputed by the code under test.

#: (description, required_languages(description)) — every detected row
#: the contract lists, then every must-NOT-detect row (expected []).
_AC1_ROWS = [
    # -- detected ------------------------------------------------------
    ("Fluent Swedish is required.",
     [("Swedish", "Fluent Swedish is required.")]),
    ("You speak and write fluent Swedish.",
     [("Swedish", "You speak and write fluent Swedish.")]),
    ("Must be fluent in German.",
     [("German", "Must be fluent in German.")]),
    ("Flytande svenska i tal och skrift.",
     [("Swedish", "Flytande svenska i tal och skrift.")]),
    ("Du behärskar svenska.",
     [("Swedish", "Du behärskar svenska.")]),
    ("Krav: svenska.",
     [("Swedish", "Krav: svenska.")]),
    ("Goda kunskaper i svenska och engelska.",
     [("Swedish", "Goda kunskaper i svenska och engelska."),
      ("English", "Goda kunskaper i svenska och engelska.")]),
    ("Must be fluent in French.",
     [("French", "Must be fluent in French.")]),
    ("Flytande spanska är ett krav.",
     [("Spanish", "Flytande spanska är ett krav.")]),
    ("Fluent Finnish is required.",
     [("Finnish", "Fluent Finnish is required.")]),
    ("Italian language proficiency is required.",
     [("Italian", "Italian language proficiency is required.")]),
    ("Fluent Dutch is required.",
     [("Dutch", "Fluent Dutch is required.")]),
    ("Fluent Danish is required.",
     [("Danish/Norwegian", "Fluent Danish is required.")]),
    ("Norska krävs.",
     [("Danish/Norwegian", "Norska krävs.")]),
    # 'or' joins levels, not languages — both are required.
    ("Fluent in German (C1 or above) and English.",
     [("German", "Fluent in German (C1 or above) and English."),
      ("English", "Fluent in German (C1 or above) and English.")]),
    # -- NOT detected --------------------------------------------------
    ("Swedish is a plus.", []),
    ("Svenska är meriterande.", []),
    ("Swedish is not required.", []),
    ("No Swedish needed.", []),
    ("Inget krav på svenska.", []),
    ("Our Swedish customers expect great support.", []),
    ("a Swedish-speaking team", []),
    ("a fluent communicator", []),
    ("German or English", []),
    # languages joined to each other by 'or'/'eller' return neither
    ("Fluent German or English is required.", []),
    ("Flytande svenska eller engelska krävs.", []),
    # outside the nine LANGUAGE_OPTIONS values
    ("Fluent Polish is required.", []),
]


@pytest.mark.parametrize("description, expected", _AC1_ROWS)
def test_ac_1(description, expected):
    """required_languages returns each required language, in the
    profile's stored spelling, with the sentence that requires it."""
    from app.services.language_requirement import required_languages

    assert required_languages(description) == expected


# ── AC-2 ────────────────────────────────────────────────────────────────

#: The contract's example note, verbatim (em dash and straight quotes).
_EXPECTED_NOTE = (
    'Requires Swedish ("Fluent Swedish is required.") '
    '— your profile lists: English.'
)


def test_ac_2():
    """language_requirement_note: None when the gate is disabled, when
    nothing is required, or when everything required is declared
    (case-insensitive); otherwise one note naming the undeclared
    language(s), quoting the first requiring sentence per language,
    listing the declared ones, at most 500 characters."""
    from app.services.language_requirement import language_requirement_note

    # gate disabled — the same rule as passes_language_filter
    assert language_requirement_note("Fluent Swedish is required.", []) is None

    # no requirement found
    assert language_requirement_note(
        "We build billing systems in Python.", ["English"]) is None

    # every required language is declared, case-insensitively
    assert language_requirement_note(
        "Fluent Swedish is required.", ["swedish"]) is None
    assert language_requirement_note(
        "Fluent Danish is required.", ["English", "DANISH/NORWEGIAN"]) is None

    # the contract's example, verbatim
    assert language_requirement_note(
        "Fluent Swedish is required.", ["English"]) == _EXPECTED_NOTE

    # two undeclared languages: both named, the first requiring
    # sentence quoted per language, the user's list on the other side
    two = language_requirement_note(
        "Fluent Swedish is required. Must be fluent in German.",
        ["English"])
    assert 'Swedish ("Fluent Swedish is required.")' in two
    assert 'German ("Must be fluent in German.")' in two
    assert two.endswith("— your profile lists: English.")

    # one ad, two undeclared languages in one sentence
    both = language_requirement_note(
        "Goda kunskaper i svenska och engelska.", ["German"])
    assert "Swedish" in both and "English" in both
    assert "German" in both  # the declared list is quoted too

    # at most 500 characters, whatever the description throws at it
    filler = "with extensive experience in distributed systems and payments " * 6
    long_ad = (
        f"Fluent Swedish is required {filler}. "
        f"Must be fluent in German {filler}. "
        f"Fluent Finnish is required {filler}."
    )
    long_note = language_requirement_note(long_ad, ["English"])
    assert long_note is not None
    assert len(long_note) <= 500
    for name in ("Swedish", "German", "Finnish"):
        assert name in long_note, f"{name} dropped from the capped note"


# ── AC-3 ────────────────────────────────────────────────────────────────
# The end-to-end seam: an English-only user, an English-written posting
# that requires fluent Swedish, and the read surfaces the note rides on.

#: English-written, requires fluent Swedish (the sentence is quoted by
#: the note, so it is pinned here exactly).
_ENGLISH_AD = (
    "We are hiring a senior backend developer for our platform team. "
    "Fluent Swedish is required. "
    "You will build billing services in Python."
)
#: Swedish-written — still trimmed for this user by the WRITTEN-IN gate
#: (unchanged by this slice).
_SWEDISH_AD = (
    "Vi söker en utvecklare till vårt team i Malmö. "
    "Du kommer att arbeta med våra system och din erfarenhet är "
    "viktig för oss."
)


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
    db.add(User(id=uid, email=f"wo19c-{uid.hex[:10]}@test.example",
                hashed_password="test-only"))
    db.flush()
    db.add(Profile(
        is_active=1, user_id=uid, full_name="Language Tester",
        cv_file_name="cv.pdf", cv_text="developer python",
        country="SE", municipality="Malmö", municipalities='["Malmö"]',
        search_queries='["utvecklare"]', languages=languages,
    ))
    db.commit()
    return uid


def _seed_job(db, *, title, description, company):
    from app.models import JobPosting

    j = JobPosting(
        source="manual", source_id=str(uuid.uuid4())[:8], title=title,
        company=company, url=f"https://x/{uuid.uuid4().hex[:6]}",
        status="new", remote=0, location="Malmö, Sweden",
        description=description,
    )
    db.add(j)
    db.commit()
    return j


def _fake_ai(monkeypatch):
    """A scripted AI service recording every job it is asked about."""
    from app.services import matcher_service
    from app.services.ai_service import AIService

    seen = {"jobs": [], "calls": []}

    def fake_match(profile_context, cv_text, job_description):
        title = job_description.split("\n")[0].replace("Title: ", "")
        if title not in seen["jobs"]:
            seen["jobs"].append(title)
        seen["calls"].append(title)
        return {"score": 80, "reasoning": "ok", "recommendation": "apply",
                "confidence": "high", "matched_skills": ["Python"],
                "missing_skills": [], "transferable_skills": []}

    svc = AIService.__new__(AIService)
    svc.model = "glm-test"
    svc.match_job = fake_match
    monkeypatch.setattr(matcher_service, "ai_service_available", lambda: True)
    monkeypatch.setattr(matcher_service, "get_ai_service", lambda: svc)
    return seen


def test_ac_3(db, client, monkeypatch):
    """The flag rides the read surfaces, never the gates: an English-only
    user keeps the English-written Swedish-requiring posting (cheap gates
    do not trim it, the AI scores it, a match row exists) and every read
    of it — list, detail, the pipeline response's top_matches — carries
    language_note quoting both sides. The written-in gate still trims a
    Swedish-written posting; the decision response stays unchanged; and
    once the user declares the language, the next read is clean with no
    re-run."""
    from app.models import MatchResult, Profile
    from app.services import matcher_service
    from tests.auth_helpers import auth_client

    uid = _seed_user_with_languages(db, '["English"]')
    english_job = _seed_job(
        db, title="Senior Backend Developer", description=_ENGLISH_AD,
        company="Acme Sensors AB")
    _seed_job(
        db, title="Utvecklare Malmö", description=_SWEDISH_AD,
        company="Bygg System AB")
    profile = db.query(Profile).filter(Profile.user_id == uid).one()

    seen = _fake_ai(monkeypatch)
    # The cheap gates must not call the new detector: if they did, this
    # probe would fail the run. (The note is a READ-time computation.)
    with monkeypatch.context() as probe:
        from app.services import language_requirement

        def _must_not_be_called(*args, **kwargs):
            raise AssertionError(
                "the cheap gates must not call the language-requirement "
                "detector — the verdict is computed when matches are read")

        probe.setattr(language_requirement, "required_languages",
                      _must_not_be_called)
        probe.setattr(language_requirement, "language_requirement_note",
                      _must_not_be_called)
        summary = matcher_service.run_matching(
            db, limit=10, profile=profile, user_id=uid, max_seconds=60)
    assert summary["status"] == "completed", summary

    # The English-written posting survived the gates, was scored, and a
    # match row exists; the Swedish-written one was trimmed as before.
    assert "Senior Backend Developer" in seen["jobs"]
    assert "Utvecklare Malmö" not in seen["jobs"], (
        "the written-in gate must still trim a Swedish-written posting "
        "for a user who declared only English")
    rows = db.query(MatchResult).filter(MatchResult.user_id == uid).all()
    assert [r.job_id for r in rows] == [english_job.id]
    match_id = rows[0].id

    auth_client(client, f"wo19c-{uid.hex[:10]}@test.example")

    # GET /matches/ and GET /matches/{id} quote both sides.
    listed = client.get("/api/v1/matches/").json()
    assert [m["id"] for m in listed] == [match_id]
    assert listed[0]["language_note"] == _EXPECTED_NOTE
    detail = client.get(f"/api/v1/matches/{match_id}").json()
    assert detail["language_note"] == _EXPECTED_NOTE

    # The pipeline response's top_matches carries the same note.
    monkeypatch.setattr(
        "app.api.v1.pipeline.run_pipeline",
        lambda **kw: {"scrape": [], "match": {"status": "completed",
                                              "jobs_considered": 1,
                                              "matches_created": 1},
                      "top_matches": [match_id]})
    hunt = client.post("/api/v1/pipeline/run", json={})
    assert hunt.status_code == 200, hunt.text
    top = hunt.json()["top_matches"]
    assert [m["id"] for m in top] == [match_id]
    assert top[0]["language_note"] == _EXPECTED_NOTE

    # The user adds Swedish: the next read is clean, with no re-run —
    # the note is recomputed from the profile, nothing is re-scored.
    profile.languages = '["English", "Swedish"]'
    db.commit()
    calls_before = len(seen["calls"])
    relisted = client.get("/api/v1/matches/").json()
    assert [m["id"] for m in relisted] == [match_id]
    assert relisted[0]["language_note"] is None
    assert len(seen["calls"]) == calls_before

    # MatchResponse — and so the decision endpoint's response — is
    # unchanged: no language_note field.
    decided = client.post(f"/api/v1/matches/{match_id}/decision",
                          json={"decision": "rejected"})
    assert decided.status_code == 200, decided.text
    assert "language_note" not in decided.json()

    # The matching prompt did not move (test_calibration pins it too).
    from app.services.ai_service import AIService

    assert AIService.matching_prompt_version() == "m2-7bc7123f"


# ── AC-4 ────────────────────────────────────────────────────────────────
# The card chip. Read as source (the component is React; the repo's
# typecheck gate proves it compiles) — the assertions pin the contract:
# the chip exists, reuses the amber eligibility chip's classes, carries
# the note as its title, and its label is translated in BOTH console
# languages.

_CHIP_LABEL_KEY = "languageRequired"


def test_ac_4():
    import pathlib
    import re

    frontend = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "src"
    card = (frontend / "components" / "MatchCard.tsx").read_text(
        encoding="utf-8")
    types = (frontend / "types" / "index.ts").read_text(encoding="utf-8")
    i18n = (frontend / "i18n" / "console.ts").read_text(encoding="utf-8")

    # The Match interface carries the field.
    assert "language_note?: string | null;" in types

    # The chip renders exactly when the note is set, with the note as
    # its title and the amber 'unverified' eligibility chip's classes.
    assert "match.language_note && (" in card, (
        "MatchCard must render a chip when match.language_note is set")
    block = card[card.index("match.language_note"):][:900]
    assert "title={match.language_note}" in block, (
        "the chip's title must be the note itself (the hover text)")
    assert "bg-signal/15" in block and "text-signal" in block, (
        "the chip reuses the amber unverified-eligibility chip's classes")
    assert f"{{t.{_CHIP_LABEL_KEY}}}" in block, (
        "the chip label comes from the console dictionary")

    # The label exists in both en and sv (consoleSv is typed as the
    # exact shape of consoleEn, so the typecheck holds the pair too).
    en, _, sv = i18n.partition("export const consoleSv")
    for half, name in ((en, "en"), (sv, "sv")):
        assert re.search(rf'{_CHIP_LABEL_KEY}:\s*"[^"]+"', half), (
            f"the chip label must exist in the {name} dictionary")
