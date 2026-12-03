"""Erasure completeness — deleting an account must delete every row
that points at the person, and no log may name their email.

Four contract tests (AC-1..AC-4):

  AC-1  _erase_local_rows also takes outcome_proposals, gmail_scan_state
        and feedback, and breaks the applications/drafts follow-up cycle
        before deleting applications — observed with foreign-key
        enforcement ON, so the missing deletes fail exactly as they do
        on Postgres (the suite engine does not enforce FKs by default;
        tests/test_multiuser.py:570 documents that blind spot).
  AC-2  no log record written during erasure — and no record from
        onboarding_service ever — names the user's email or its local
        part, while httpx's own INFO request line for Resend contact
        calls is still emitted with only the address masked.
  AC-3  one Alembic data migration (name containing '_erasure_') purges
        the rows of users erased before the route covered these tables.
  AC-4  the privacy notice, the Settings → Your data copy and the route
        docstring say the same thing erasure does.
"""

import logging
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text as sa_text

from app.core.database import SessionLocal, engine
from app.core.timeutil import utc_now
from app.main import app
from app.models import (
    AIJob,
    AIUsage,
    Application,
    ApplicationDraft,
    Feedback,
    GmailScanState,
    JobPosting,
    MatchResult,
    OutcomeProposal,
    Profile,
    User,
)

# Every personal table AC-1 holds erasure to, model -> table name.
PERSONAL_TABLES = (
    (OutcomeProposal, "outcome_proposals"),
    (GmailScanState, "gmail_scan_state"),
    (Feedback, "feedback"),
    (Application, "applications"),
    (ApplicationDraft, "application_drafts"),
    (MatchResult, "match_results"),
    (Profile, "profiles"),
    (AIUsage, "ai_usage"),
    (AIJob, "ai_jobs"),
)


@pytest.fixture(scope="module")
def client():
    """Same shape as test_multiuser's: TestClient lifespan runs init_db
    (alembic owns the schema — create_all cannot order the FK cycle)."""
    with TestClient(app) as c:
        yield c
    engine.dispose()


@pytest.fixture()
def db():
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@contextmanager
def _foreign_keys_enforced_on_every_connection():
    """Turn FK enforcement on for EVERY connection the route's session
    checks out, then leave no trace.

    The suite engine binds SQLite, which does NOT enforce foreign keys by
    default — that is exactly why the missing deletes were invisible
    locally while failing on Postgres (test_multiuser.py:570). An
    engine-level 'connect' listener issues PRAGMA foreign_keys=ON on each
    NEW connection; engine.dispose() first, so pooled connections created
    before this point cannot sneak through un-enforced. Guarded on the
    dialect: Postgres enforces FKs already and rejects the PRAGMA. The
    listener is removed and the pool disposed again on exit, so no later
    test inherits enforcement (tests/test_robustness.py:444 deletes
    parent rows in an order that only works un-enforced).
    """
    is_sqlite = engine.dialect.name == "sqlite"

    def _connect(dbapi_conn, connection_record):  # pragma: no cover - trivial
        if not is_sqlite:
            return
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    event.listen(engine, "connect", _connect)
    engine.dispose()  # pooled connections must not pre-date the listener
    try:
        yield
    finally:
        event.remove(engine, "connect", _connect)
        engine.dispose()  # and none may outlive it


def _seed_full_chain(db, tag):
    """The REAL personal footprint of one user, every foreign key set:
    match -> draft -> application -> follow-up application (follow_up_of_id)
    -> follow-up draft (follow_up_application_id, the cycle half that
    points BACK at applications) -> outcome proposal on the application,
    plus gmail_scan_state, feedback, ai_usage and a queued ai_job."""
    from tests.auth_helpers import get_or_create_user

    email = f"{tag}-{uuid.uuid4().hex[:6]}@test.example"
    uid = get_or_create_user(email)  # users row + Profile

    job = JobPosting(
        source="manual",
        source_id=f"{tag}-{uuid.uuid4().hex[:8]}",
        title="Dev",
        company="X",
        url=f"https://x/{uuid.uuid4().hex[:6]}",
        status="matched",
    )
    db.add(job)
    db.flush()

    match = MatchResult(
        user_id=uid, job_id=job.id, score=88,
        tier="excellent_match", decision="approved",
    )
    db.add(match)
    db.flush()

    draft = ApplicationDraft(
        user_id=uid, job_id=job.id, match_id=match.id,
        cover_letter=f"{tag} cover letter", tailored_cv=f"{tag} tailored cv",
        changes_summary="[]", status="ready",
    )
    db.add(draft)
    db.flush()

    application = Application(
        user_id=uid, job_id=job.id, match_id=match.id, draft_id=draft.id,
        method="email", status="sent", subject=f"{tag} subject",
        body=f"{tag} body", target_email="boss@acme.example",
    )
    db.add(application)
    db.flush()

    follow_up_application = Application(
        user_id=uid, job_id=job.id, match_id=match.id, draft_id=None,
        method="email", status="sent", follow_up_of_id=application.id,
        subject=f"{tag} follow-up subject", body=f"{tag} follow-up body",
        target_email="boss@acme.example",
    )
    db.add(follow_up_application)
    db.flush()

    follow_up_draft = ApplicationDraft(
        user_id=uid, job_id=job.id, match_id=match.id,
        follow_up_application_id=application.id,  # the cycle: draft -> application
        cover_letter=f"{tag} follow-up letter",
        tailored_cv=f"{tag} follow-up cv", changes_summary="[]",
        status="ready",
    )
    db.add(follow_up_draft)

    db.add(OutcomeProposal(
        user_id=uid, application_id=application.id,
        proposed_status="rejected", source="reply_detection",
        evidence_message_id=f"msg-{uuid.uuid4().hex[:10]}",
        evidence_from="boss@acme.example",
        evidence_subject="Re: your application", reason="matched phrase",
    ))
    db.add(GmailScanState(user_id=uid, scan_cursor="e:1690000000",
                          last_scan_at=utc_now()))
    db.add(Feedback(user_id=uid, category="bug",
                    message=f"{tag} the scores are wrong"))
    db.add(AIUsage(user_id=uid, kind="tailor", model="glm-test",
                   prompt_tokens=10, completion_tokens=5))
    db.add(AIJob(user_id=uid, kind="tailor", subject_id=draft.id,
                 status="queued"))
    db.commit()
    return email, uid


def _personal_counts(db, uid):
    return {name: db.query(model).filter(model.user_id == uid).count()
            for model, name in PERSONAL_TABLES}


class TestAC1ErasureTakesEveryPersonalRow:
    def test_ac_1(self, client, db):
        from tests.auth_helpers import auth_client

        email_a, uid_a = _seed_full_chain(db, "ec1a")
        email_b, uid_b = _seed_full_chain(db, "ec1b")
        before_b = _personal_counts(db, uid_b)

        auth_client(client, email_a)
        try:
            with _foreign_keys_enforced_on_every_connection():
                r = client.delete("/api/v1/account/delete")
        except Exception as exc:  # TestClient re-raises the route's 500
            pytest.fail(
                f"erasure raised {exc!r} — with foreign keys enforced, a "
                "row still pointing at applications blocks the delete "
                "(outcome_proposals.application_id and "
                "application_drafts.follow_up_application_id)"
            )
        finally:
            client.headers.pop("Authorization", None)

        assert r.status_code == 200, f"erasure returned {r.status_code}: {r.text[:300]}"

        db.expire_all()
        after_a = _personal_counts(db, uid_a)
        assert after_a == {name: 0 for _, name in PERSONAL_TABLES}, (
            f"rows of the erased user survived: {after_a} — every table "
            "that points at the person must go in the same erasure commit"
        )
        # the tombstone itself carries no personal data and is out of scope
        tomb = db.query(User).filter(User.id == uid_a).one()
        assert tomb.is_active is False

        assert _personal_counts(db, uid_b) == before_b, (
            "erasing user A touched user B's rows"
        )


# --- AC-2 -----------------------------------------------------------------
#
# The Resend mock: httpx's REAL client runs against an httpx.MockTransport,
# so httpx itself emits its genuine INFO request records (the line that
# carries the address in the path, DELETE .../contacts/{email}, and in the
# query, GET .../contacts?email=...). Non-2xx bodies deliberately echo the
# address and its local part: onboarding_service logs resp.text, so the
# redaction has to survive provider-echoed text too.

UNRELATED_URL = "https://unrelated.example/ping?token=abc123"


def _resend_handler(mode, address, local_part):
    """`mode` picks what the provider does with every Resend call."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.resend.com" not in str(request.url):
            return httpx.Response(200, json={"ok": True})  # unrelated traffic
        if mode == "raise":
            raise httpx.ConnectError("mock transport refuses the call")
        if mode == "204":
            return httpx.Response(204)
        if mode == "lookup_empty":
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200)
        # 500 whose body echoes the address in both forms
        return httpx.Response(
            500,
            text=f'{{"message":"cannot process {address} (was {local_part})"}}',
        )

    return handler


class TestAC2NoLogRecordNamesTheEmailAddress:
    def test_ac_2(self, client, monkeypatch, caplog):
        from app.core import config as cfg
        from app.services import onboarding_service
        from tests.auth_helpers import auth_client, get_or_create_user

        caplog.set_level(logging.DEBUG)  # every logger, everything it says
        monkeypatch.setattr(cfg.settings, "RESEND_API_KEY", "re_test_key")
        monkeypatch.setattr(cfg.settings, "ONBOARDING_EMAILS_ENABLED", True)

        # One distinctive stem shared by every address this test uses: any
        # leak of an address OR of a local part matches it.
        stem = f"nolog-{uuid.uuid4().hex[:8]}"

        def install(mode, address):
            """Wrap the four module-level httpx verbs onboarding_service
            calls, routing each through a real httpx.Client on the mock."""
            transport = httpx.MockTransport(
                _resend_handler(mode, address, address.split("@")[0])
            )

            def verb(method):
                def call(url, **kwargs):
                    with httpx.Client(transport=transport) as real:
                        return real.request(method, url, **kwargs)

                return call

            for name in ("post", "get", "patch", "delete"):
                monkeypatch.setattr(httpx, name, verb(name.upper()))

        def messages():
            return [r.getMessage() for r in caplog.records]

        def assert_no_address(where):
            leaks = [
                (r.name, r.levelname, r.getMessage())
                for r in caplog.records
                if stem in r.getMessage()
            ]
            assert not leaks, (
                f"{where}: log records name the user's email address "
                f"(or its local part): {leaks[:4]}"
            )

        def assert_resend_line_still_logged(where, method):
            """httpx's own INFO request record must SURVIVE, masked."""
            masked = [
                r.getMessage() for r in caplog.records
                if r.levelno == logging.INFO
                and "api.resend.com/contacts" in r.getMessage()
                and method in r.getMessage()
            ]
            assert masked, (
                f"{where}: httpx's INFO request record for the Resend "
                f"{method} contact call is missing — the address must be "
                "masked, the record must not be dropped"
            )

        def assert_unrelated_traffic_unchanged(where):
            httpx.get(UNRELATED_URL)
            assert any(UNRELATED_URL in m for m in messages()), (
                f"{where}: the unrelated request to {UNRELATED_URL} was "
                "not logged verbatim — only Resend contact URLs may be "
                "masked"
            )

        # -- erasure: 204 reply, 500 reply, transport that raises --------
        for mode in ("204", "500", "raise"):
            where = f"erasure/{mode}"
            caplog.clear()
            address = f"{stem}-erase-{mode}@example.com"
            install(mode, address)
            uid = get_or_create_user(address)
            auth_client(client, address)
            try:
                r = client.delete("/api/v1/account/delete")
            finally:
                client.headers.pop("Authorization", None)
            assert r.status_code == 200, f"{where}: {r.status_code}: {r.text[:200]}"
            assert_no_address(where)
            assert any(
                "GDPR erasure" in m and str(uid) in m for m in messages()
            ), f"{where}: the erasure record must name the user id"
            assert_unrelated_traffic_unchanged(where)
            if mode != "raise":  # a raising transport never gets a response
                assert_resend_line_still_logged(where, "DELETE")

        # -- erasure whose local half fails after the identity delete ----
        # (the existing alarm path: critical + re-raise)
        from app.api.v1 import account as account_api

        caplog.clear()
        alarm_address = f"{stem}-alarm@example.com"
        install("204", alarm_address)
        alarm_uid = get_or_create_user(alarm_address)

        def broken_erase(db, user, uid, user_email):
            raise RuntimeError("simulated local-cascade failure")

        # NB: restore by re-setattr, never monkeypatch.undo() — undo() would
        # also tear down the RESEND_API_KEY / ONBOARDING_EMAILS_ENABLED
        # patches the scenarios below still need.
        real_erase = account_api._erase_local_rows
        monkeypatch.setattr(account_api, "_erase_local_rows", broken_erase)
        auth_client(client, alarm_address)
        try:
            with pytest.raises(RuntimeError):
                client.delete("/api/v1/account/delete")
        finally:
            monkeypatch.setattr(account_api, "_erase_local_rows", real_erase)
            client.headers.pop("Authorization", None)
        assert_no_address("erasure/alarm")
        assert any(
            "GDPR erasure" in m and str(alarm_uid) in m and "INCOMPLETE" in m
            for m in messages()
        ), "the operator alarm must name the user id"

        # -- notify_signup: 500 reply and raising transport ---------------
        for mode in ("500", "raise"):
            where = f"notify_signup/{mode}"
            caplog.clear()
            address = f"{stem}-signup-{mode}@example.com"
            install(mode, address)
            onboarding_service.notify_signup(address, "Zoe", None)
            assert_no_address(where)
            assert_unrelated_traffic_unchanged(where)
            if mode != "raise":
                assert_resend_line_still_logged(where, "POST")

        # -- update_contact_first_name: 500, raising, and no contact ------
        for mode in ("500", "raise"):
            where = f"name_sync/{mode}"
            caplog.clear()
            address = f"{stem}-sync-{mode}@example.com"
            install(mode, address)
            onboarding_service.update_contact_first_name(address, "Zoe")
            assert_no_address(where)
            assert_unrelated_traffic_unchanged(where)
            if mode != "raise":
                assert_resend_line_still_logged(where, "GET")

        where = "name_sync/no-contact"
        caplog.clear()
        address = f"{stem}-sync-none@example.com"
        install("lookup_empty", address)
        assert onboarding_service.update_contact_first_name(address, "Zoe") is False
        assert_no_address(where)
        assert any(
            "no Resend contact" in m for m in messages()
        ), "the skip record must still be written (without the address)"
        assert_resend_line_still_logged(where, "GET")
        assert_unrelated_traffic_unchanged(where)


# --- AC-3 -----------------------------------------------------------------
#
# The data migration that purges the rows of users erased before the
# route covered these tables. Everything happens in a THROWAWAY SQLite
# file under tmp_path — never the suite database conftest owns.

# The revision the erasure migration revises (the head this task started
# from: 20261115_e6b2a8d4c0f9_wo22_applications_link_recovery).
ERASURE_PARENT_REVISION = "e6b2a8d4c0f9"

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"

MIGRATION_TABLES = (
    "outcome_proposals",
    "gmail_scan_state",
    "feedback",
    "ai_usage",
    "ai_jobs",
)


def _schema_shape(eng):
    """Every table's columns, indexes and foreign keys — the shape a
    data-only migration must leave byte-for-byte identical."""
    inspector = sa_inspect(eng)
    shape = {}
    for table in sorted(inspector.get_table_names()):
        shape[table] = {
            "columns": [
                (c["name"], str(c["type"]), c["nullable"])
                for c in inspector.get_columns(table)
            ],
            "indexes": sorted(
                (i["name"], tuple(i["column_names"]), i["unique"])
                for i in inspector.get_indexes(table)
            ),
            "foreign_keys": sorted(
                (fk["referred_table"], tuple(fk["constrained_columns"]))
                for fk in inspector.get_foreign_keys(table)
            ),
        }
    return shape


def _row_counts(eng):
    inspector = sa_inspect(eng)
    with eng.connect() as conn:
        return {
            table: conn.execute(sa_text(f"SELECT COUNT(*) FROM {table}")).scalar()
            for table in sorted(inspector.get_table_names())
            if table != "alembic_version"
        }


class TestAC3ErasureDataMigration:
    def test_ac_3(self, tmp_path):
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from alembic import command
        from app.core.orm import Base

        script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
        heads = script.get_heads()
        assert len(heads) == 1, f"the revision graph has {len(heads)} heads"
        head_path = Path(script.get_revision(heads[0]).path)
        assert "_erasure_" in head_path.name, (
            f"head migration is {head_path.name}, not the erasure data "
            "migration"
        )

        url = f"sqlite:///{tmp_path / 'erasure_migration.db'}"
        cfg = Config(str(ALEMBIC_INI))
        cfg.set_main_option("sqlalchemy.url", url)
        eng = create_engine(url)
        try:
            # The schema of the revision the migration revises: create_all
            # builds the metadata's shape, stamping PARENT records it as
            # that revision (conftest.stamp_alembic_head's approach).
            Base.metadata.create_all(eng)
            command.stamp(cfg, ERASURE_PARENT_REVISION)

            erased_uid = uuid.uuid4()
            live_uid = uuid.uuid4()

            def _footprint(session, uid, job, application, tag):
                session.add(OutcomeProposal(
                    user_id=uid, application_id=application,
                    proposed_status="rejected", source="sweep",
                    evidence_message_id=None, reason=f"{tag} sweep",
                ))
                session.add(GmailScanState(user_id=uid, scan_cursor="e:1"))
                session.add(Feedback(user_id=uid, category="idea",
                                     message=f"{tag} message"))
                session.add(AIUsage(user_id=uid, kind="tailor",
                                    model="glm-test", prompt_tokens=1,
                                    completion_tokens=1))
                session.add(AIJob(user_id=uid, kind="suggest",
                                  subject_id=job, status="queued"))
                session.add(Profile(user_id=uid, is_active=1,
                                    full_name=tag, country="SE"))

            with Session(eng) as session:
                for uid, email, active in (
                    (erased_uid, f"erased-{erased_uid}@deleted.invalid", False),
                    (live_uid, f"live-{uuid.uuid4().hex[:8]}@test.example", True),
                ):
                    user = User(id=uid, email=email, is_active=active,
                                hashed_password="x")
                    job = JobPosting(
                        source="manual", source_id=f"mig-{uid.hex[:8]}",
                        title="Dev", company="X",
                        url=f"https://x/{uid.hex[:8]}", status="matched",
                    )
                    session.add(user)
                    session.add(job)
                    session.flush()
                    match = MatchResult(user_id=uid, job_id=job.id, score=50,
                                        tier="good_match")
                    session.add(match)
                    session.flush()
                    application = Application(
                        user_id=uid, job_id=job.id, match_id=match.id,
                        method="manual", status="sent",
                    )
                    session.add(application)
                    session.flush()
                    _footprint(
                        session, uid, job.id, application.id,
                        "erased" if not active else "live",
                    )
                session.commit()

            schema_before = _schema_shape(eng)
            counts_before = _row_counts(eng)

            command.upgrade(cfg, "head")

            schema_after = _schema_shape(eng)
            counts_after = _row_counts(eng)
            assert schema_after == schema_before, (
                "the erasure migration changed the schema — it is data-only"
            )

            with eng.connect() as conn:
                stamped = conn.execute(
                    sa_text("SELECT version_num FROM alembic_version")
                ).scalar()
            assert stamped == heads[0], "database is not at the new head"

            # the erased user's rows are gone from all five tables
            with Session(eng) as session:
                for model, table in (
                    (OutcomeProposal, "outcome_proposals"),
                    (GmailScanState, "gmail_scan_state"),
                    (Feedback, "feedback"),
                    (AIUsage, "ai_usage"),
                    (AIJob, "ai_jobs"),
                ):
                    left = (
                        session.query(model)
                        .filter(model.user_id == erased_uid)
                        .count()
                    )
                    assert left == 0, (
                        f"{table}: {left} row(s) of the erased user survived "
                        "the migration"
                    )
                    kept = (
                        session.query(model)
                        .filter(model.user_id == live_uid)
                        .count()
                    )
                    assert kept == 1, (
                        f"{table}: the LIVE user's rows were touched "
                        f"({kept} left)"
                    )
                # nothing else moved: every table outside the five keeps
                # exactly the rows it had
                expected = {
                    table: (
                        counts_before[table] - 1
                        if table in MIGRATION_TABLES
                        else counts_before[table]
                    )
                    for table in counts_before
                }
                assert counts_after == expected, (
                    f"the migration touched more than the erased user's "
                    f"rows: {counts_after} != {expected}"
                )

            # downgrade is a no-op BY DESIGN — deleted personal data is
            # not restored
            command.downgrade(cfg, ERASURE_PARENT_REVISION)
            assert _schema_shape(eng) == schema_after, (
                "downgrade changed the schema"
            )
            assert _row_counts(eng) == counts_after, (
                "downgrade restored deleted personal data"
            )
        finally:
            eng.dispose()


# --- AC-4 -----------------------------------------------------------------
#
# What the product tells the user must match what erasure does. The two
# data classes this task added to the delete are feedback messages and
# the Gmail reply-detection data — the notice, the Settings copy and the
# route docstring all have to name them.

REPO_ROOT = Path(__file__).resolve().parents[2]

EN_FEEDBACK = "your feedback messages"
EN_GMAIL = "your Gmail reply-detection data"
SV_FEEDBACK = "dina feedbackmeddelanden"
SV_GMAIL = "din data från Gmail-svarsdetekteringen"


def _privacy_sections(text):
    """{section number: [English block, Swedish block]} — privacyEn and
    privacySv each render the same numbered sections in file order."""
    marks = [(m.group(1), m.start()) for m in re.finditer(r'\bn: "(\d{2})"', text)]
    sections = {}
    for i, (number, start) in enumerate(marks):
        end = marks[i + 1][1] if i + 1 < len(marks) else len(text)
        sections.setdefault(number, []).append(text[start:end])
    return sections


def _console_data_blocks(text):
    """The two `data: {` dictionaries — English first, Swedish second."""
    starts = [m.start() for m in re.finditer(r"^  data: \{", text, re.MULTILINE)]
    assert len(starts) == 2, f"expected 2 data blocks, found {len(starts)}"
    return [text[starts[0]:starts[1]], text[starts[1]:]]


class TestAC4TheCopyMatchesTheErasure:
    def test_ac_4(self):
        from app.api.v1.account import delete_account

        privacy = (REPO_ROOT / "frontend/src/i18n/privacy.ts").read_text()
        console = (REPO_ROOT / "frontend/src/i18n/console.ts").read_text()

        # 1. the privacy notice: the erasure paragraph (07), the retention
        #    list (06) and the "what we collect" list (02) — in BOTH
        #    languages, with the same phrases.
        sections = _privacy_sections(privacy)
        for number, what in (
            ("02", "the 'What we collect' list"),
            ("06", "the 'Everything personal' retention list"),
            ("07", "the erasure paragraph"),
        ):
            blocks = sections[number]
            assert len(blocks) == 2, (
                f"section {number} appears {len(blocks)} times — expected "
                "one English and one Swedish copy"
            )
            assert EN_FEEDBACK in blocks[0], (
                f"privacy section {number} (English, {what}) does not name "
                "feedback messages"
            )
            assert EN_GMAIL in blocks[0], (
                f"privacy section {number} (English, {what}) does not name "
                "the Gmail reply-detection data"
            )
            assert SV_FEEDBACK in blocks[1], (
                f"privacy section {number} (Swedish, {what}) does not name "
                "feedback messages"
            )
            assert SV_GMAIL in blocks[1], (
                f"privacy section {number} (Swedish, {what}) does not name "
                "the Gmail reply-detection data"
            )

        # 2. Settings → Your data: both the screen body and the delete
        #    confirmation dialog, in both languages.
        en, sv = _console_data_blocks(console)
        for label, block, feedback, gmail in (
            ("English", en, EN_FEEDBACK, EN_GMAIL),
            ("Swedish", sv, SV_FEEDBACK, SV_GMAIL),
        ):
            body = block.split("body:")[1].split("exportFailed")[0]
            confirm = block.split("deleteConfirm:")[1].split("deleteFailed")[0]
            for where, text in (("body", body), ("deleteConfirm", confirm)):
                assert feedback in text, (
                    f"console.ts {label} data.{where} does not name "
                    "feedback messages among what deletion removes"
                )
                assert gmail in text, (
                    f"console.ts {label} data.{where} does not name the "
                    "Gmail reply-detection data among what deletion removes"
                )

        # 3. the route docstring names the tables it deletes
        doc = delete_account.__doc__ or ""
        for table in ("outcome_proposals", "gmail_scan_state", "feedback"):
            assert table in doc, (
                f"delete_account's docstring does not list {table} among "
                "the erased tables"
            )
