"""Erasure must delete every stored CV file — or say that it did not.

Four contract tests (AC-1..AC-4), one module-level function each so the
node ids are exactly ...::test_ac_1 .. test_ac_4:

  AC-1  SupabaseStorage.delete tells three outcomes apart: deleted
        (200/204 -> True), absent (404/400 carrying Supabase's
        NoSuchKey / 'Object not found' body -> False), and everything
        else — 500/403/429, a missing bucket, a body that is not the
        absent-object one, a connection error — raises naming the
        status and never the service key.
  AC-2  DELETE /api/v1/account/delete answers 200 only when every
        stored file of the person is gone, on the first call and on
        every retry: keys are remembered in pending_file_deletions
        before the rows die, and a key is forgotten only once its file
        is deleted or does not exist.
  AC-3  A CV replaced by a re-upload whose deletion failed is not lost:
        its key is remembered, so the account deletion takes the file.
  AC-4  The pending_file_deletions table: shape, the migration that
        creates it, LOCKED_SERVICE_TABLES membership, and that the
        service session (never a request session) remembers keys —
        twice in a row and from four threads at once.
"""

import shutil
import tempfile
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Integer, String, Uuid

from app.core.database import SessionLocal, engine
from app.main import app
from tests.fakes.fake_ai import FakeAI, fake_service

BUCKET = "cvs"

# The fake Supabase service key, assembled at runtime — never a literal
# that reads like a credential.
SERVICE_KEY = "sb-" + "k" * 40


@pytest.fixture(scope="module", autouse=True)
def _schema():
    """Alembic owns the suite's schema, and this module's table must
    exist even when the node under test runs alone (test_ac_4 never
    touches a route, so no TestClient lifespan has run for it)."""
    from app.core.database import init_db

    init_db()
    yield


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


# Captured at import: _mount may be asked to swap handlers several times
# inside one test, and each swap must wrap the REAL constructor — not the
# previous swap (whose handler would keep answering).
_REAL_CLIENT = httpx.Client


def _mount(monkeypatch, handler):
    """Every httpx.Client the process builds answers through `handler`
    (httpx.MockTransport) — Supabase Storage's REST calls included. The
    suite never leaves the machine; traffic the handler does not own
    gets whatever answer it hands back."""
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)


class FakeBucket:
    """A private Supabase Storage bucket behind httpx.MockTransport.

    Objects live in a dict keyed by "<bucket>/<object path>" — the same
    shape SupabaseStorage returns as its storage key. While `broken` is
    set every DELETE answers 500 (the outage under test); an object that
    is not there answers 404 with Supabase's NoSuchKey body, exactly as
    the real service does.

    `delay` is how long a DELETE takes: real storage is not instant, and
    a stand-in that answers at once hides every pool fault. Only the
    buckets in `buckets` exist: any other answers 404 'Bucket not found'
    and an empty name 400 'Bucket name invalid', the service's own answers
    (supabase/storage: from() in src/storage/storage.ts, findBucketById in
    src/storage/database/pg.ts). Safe under a burst (one lock, no sleep
    inside). While `broken` is not set, the keys in `refuse` still answer
    500.
    """

    def __init__(self, delay: float = 0.0):
        self.objects: dict[str, bytes] = {}
        self.broken = False
        self.refuse: set[str] = set()
        self.delete_requests: list[str] = []
        self.delay = delay
        self.buckets = {BUCKET}
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/storage/v1/object/" not in url:
            return httpx.Response(200, json={"ok": True})  # unrelated traffic
        path = url.split("/storage/v1/object/", 1)[1]
        if request.method == "POST":
            with self._lock:
                self.objects[path] = request.content
            return httpx.Response(200, json={"Key": path})
        if request.method == "GET":
            if path in self.objects:
                return httpx.Response(200, content=self.objects[path])
            return httpx.Response(
                404, json={"code": "NoSuchKey", "message": "Object not found"}
            )
        if request.method == "DELETE":
            with self._lock:
                self.delete_requests.append(path)
            time.sleep(self.delay)
            with self._lock:
                if self.broken or path in self.refuse:
                    return httpx.Response(500, text="storage backend unavailable")
                bucket = path.partition("/")[0]
                if not bucket:
                    return httpx.Response(
                        400,
                        json={
                            "statusCode": "400",
                            "error": "Invalid Input",
                            "code": "InvalidBucketName",
                            "message": "Bucket name invalid",
                        },
                    )
                if bucket not in self.buckets:
                    return httpx.Response(
                        404,
                        json={
                            "statusCode": "404",
                            "code": "NoSuchBucket",
                            "error": "NoSuchBucket",
                            "message": "Bucket not found",
                        },
                    )
                if path in self.objects:
                    del self.objects[path]
                    return httpx.Response(200, json={"ok": True})
            return httpx.Response(
                404, json={"code": "NoSuchKey", "message": "Object not found"}
            )
        return httpx.Response(405, text="unsupported")


def _fake_bucket_storage(monkeypatch, bucket: FakeBucket):
    """The REAL SupabaseStorage, pointed at a fake bucket: the settings
    it reads are patched, its HTTP goes through httpx.MockTransport."""
    from app.core.config import settings
    from app.services.storage import SupabaseStorage

    monkeypatch.setattr(settings, "SUPABASE_URL", "https://storage-test.example")
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", SERVICE_KEY)
    monkeypatch.setattr(settings, "SUPABASE_STORAGE_BUCKET", BUCKET)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "supabase")
    _mount(monkeypatch, bucket.handler)
    return SupabaseStorage()


def _plain_pdf(monkeypatch):
    """CV parsing is not under test here: the 'PDF' carries its text."""
    from app.services.file_service import FileService

    monkeypatch.setattr(
        FileService, "validate_pdf", staticmethod(lambda c, max_size_mb=5: True)
    )
    monkeypatch.setattr(
        FileService,
        "extract_text_from_pdf",
        staticmethod(lambda c: c[len(b"%PDF-1.4 "):].decode("utf-8")),
    )


def _upload(client, text="A CV with text in it."):
    return client.post(
        "/api/v1/profile/upload",
        files={
            "file": (
                f"cv-{uuid.uuid4().hex[:6]}.pdf",
                b"%PDF-1.4 " + text.encode("utf-8"),
                "application/pdf",
            )
        },
    )


def _remembered(db, uid) -> set[str]:
    from app.models import PendingFileDeletion

    return {
        key
        for (key,) in db.query(PendingFileDeletion.storage_key)
        .filter(PendingFileDeletion.supabase_uid == uid)
        .all()
    }


# --- AC-1 -----------------------------------------------------------------


def test_ac_1(monkeypatch):
    """Three outcomes, told apart: deleted (200/204 -> True), absent
    (404/400 with Supabase's NoSuchKey / 'Object not found' body ->
    False), everything else raises naming the status — never the service
    key. LocalStorage is unchanged."""
    from app.services.storage import LocalStorage

    key = f"{BUCKET}/cv-{uuid.uuid4().hex[:10]}.pdf"

    def mount(status, body):
        """The real backend, with storage answering exactly one canned
        response to the DELETE under test."""
        from app.services.storage import SupabaseStorage

        _mount(
            monkeypatch, lambda request: httpx.Response(status, content=body)
        )
        return SupabaseStorage()

    # Deleted: 200 and 204 are both "something was removed".
    for status in (200, 204):
        assert mount(status, b"").delete(key) is True, (
            f"a {status} answer must read as 'deleted'"
        )

    # Absent: 404 or 400 (Supabase's older form) whose body is the
    # service's own 'this object does not exist'.
    absent = [
        (404, b'{"code": "NoSuchKey"}'),
        (
            400,
            b'{"statusCode": "404", "error": "not_found", '
            b'"message": "Object not found"}',
        ),
    ]
    for status, body in absent:
        assert mount(status, body).delete(key) is False, (
            f"a {status} NoSuchKey answer must read as 'nothing to delete'"
        )

    # Everything else raises — including 404/400 answers that are about
    # something else (a missing bucket, a bare Not Found, an HTML error
    # page from a proxy).
    other = [
        (500, b'{"message": "internal error"}'),
        (403, b'{"message": "not allowed"}'),
        (429, b'{"message": "rate limited"}'),
        (404, b'{"code": "NoSuchBucket", "message": "Bucket not found"}'),
        (
            400,
            b'{"statusCode": "404", "error": "Bucket not found", '
            b'"message": "Bucket not found"}',
        ),
        (404, b'{"statusCode": "404", "error": "Not Found"}'),
        (404, b"<html><body>Not Found</body></html>"),
    ]
    for status, body in other:
        with pytest.raises(Exception) as excinfo:
            mount(status, body).delete(key)
        message = str(excinfo.value)
        assert str(status) in message, (
            f"a {status} answer must raise naming the status, got {message!r}"
        )
        assert SERVICE_KEY not in message, (
            f"the raised error names the service key: {message!r}"
        )

    # A connection error propagates too — swallowing it is what made
    # every failure read as 'nothing to delete'.
    def refuse(request):
        raise httpx.ConnectError("mock transport refuses the call")

    from app.core.config import settings
    from app.services.storage import SupabaseStorage

    monkeypatch.setattr(settings, "SUPABASE_URL", "https://storage-test.example")
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", SERVICE_KEY)
    monkeypatch.setattr(settings, "SUPABASE_STORAGE_BUCKET", BUCKET)
    _mount(monkeypatch, refuse)
    with pytest.raises(httpx.HTTPError) as excinfo:
        SupabaseStorage().delete(key)
    assert SERVICE_KEY not in str(excinfo.value)

    # LocalStorage is unchanged: a file that is there goes (True), a
    # path that is not returns False, and neither raises.
    local_dir = Path(tempfile.mkdtemp())
    try:
        present = local_dir / "present.pdf"
        present.write_bytes(b"%PDF-1.4 local")
        assert LocalStorage().delete(str(present)) is True
        assert LocalStorage().delete(str(present)) is False
    finally:
        shutil.rmtree(local_dir, ignore_errors=True)


# --- AC-4 -----------------------------------------------------------------

EXPECTED_COLUMNS = {"id", "supabase_uid", "storage_key", "created_at"}


def test_ac_4(db, monkeypatch, tmp_path):
    """The pending_file_deletions table: created by one migration whose
    file name says so (found by name, so later migrations do not turn
    this red), a locked service table in rls_sql and in no other list,
    unwritable by a request session on Postgres — and remembering a key
    twice, even from four threads at once, is not an error."""
    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine
    from sqlalchemy import inspect as sa_inspect

    from alembic import command
    from app.core import rls_sql
    from app.models import PendingFileDeletion
    from app.services import file_deletions

    # --- the migration: exactly one *_pending_file_deletions* file, on
    # the head's lineage, revising a real revision of the chain ---
    backend_dir = Path(__file__).resolve().parent.parent
    versions = backend_dir / "alembic" / "versions"
    files = sorted(p.name for p in versions.glob("*_pending_file_deletions*.py"))
    assert files, "no migration file name contains '_pending_file_deletions'"
    script = ScriptDirectory.from_config(
        AlembicConfig(str(backend_dir / "alembic.ini"))
    )
    heads = script.get_heads()
    assert len(heads) == 1, f"the alembic graph forked: {heads}"
    lineage = list(script.iterate_revisions(heads[0], "base"))
    found = [
        rev for rev in lineage
        if "_pending_file_deletions" in Path(rev.path).name
    ]
    assert len(found) == 1, (
        f"expected exactly one migration file named "
        f"*_pending_file_deletions* on the head's lineage, found "
        f"{[Path(rev.path).name for rev in found]}"
    )
    revision = found[0]
    target = revision.down_revision
    assert isinstance(target, str) and target, (
        "the migration has no down_revision to downgrade to"
    )
    assert script.get_revision(target) is not None, (
        "the migration does not revise a real revision of the chain"
    )

    # --- upgrade and downgrade, on a throwaway SQLite file ---
    url = f"sqlite:///{tmp_path / 'pending_file_deletions.db'}"
    cfg = AlembicConfig(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    scratch = create_engine(url)
    try:
        inspector = sa_inspect(scratch)
        assert "pending_file_deletions" in inspector.get_table_names()
        columns = inspector.get_columns("pending_file_deletions")
        assert {c["name"] for c in columns} == EXPECTED_COLUMNS, (
            f"the migration built something else: "
            f"{sorted(c['name'] for c in columns)}"
        )
        indexed = {
            tuple(i["column_names"])
            for i in inspector.get_indexes("pending_file_deletions")
        }
        assert ("supabase_uid",) in indexed, (
            "supabase_uid carries no index — every erasure retry and "
            "every operator lookup scans the table"
        )
        # SQLite exposes a UNIQUE constraint through get_unique_constraints
        # (its implicit auto-index is not listed); Postgres through the
        # unique index. Either shape satisfies "one row per key".
        unique_backed = {
            tuple(i["column_names"])
            for i in inspector.get_indexes("pending_file_deletions")
            if i["unique"]
        } | {
            tuple(c["column_names"])
            for c in inspector.get_unique_constraints("pending_file_deletions")
        }
        assert ("storage_key",) in unique_backed, "storage_key is not unique"

        command.downgrade(cfg, target)
        assert "pending_file_deletions" not in sa_inspect(
            scratch
        ).get_table_names(), (
            "the downgrade to its own down_revision left the table behind"
        )
    finally:
        scratch.dispose()
    assert len(script.get_heads()) == 1, "still exactly one head after all of that"

    # --- the model's shape: no user_id, uid-keyed, unique key ---
    cols = PendingFileDeletion.__table__.c
    assert set(cols.keys()) == EXPECTED_COLUMNS, sorted(cols.keys())
    assert cols["id"].primary_key and isinstance(cols["id"].type, Integer)
    assert isinstance(cols["supabase_uid"].type, Uuid), (
        "supabase_uid must be a Uuid column — it keys the person"
    )
    assert not cols["supabase_uid"].nullable and cols["supabase_uid"].index
    assert not cols["storage_key"].nullable and cols["storage_key"].unique
    assert isinstance(cols["storage_key"].type, String)
    assert not cols["created_at"].nullable
    assert "user_id" not in cols, (
        "a user_id column would put the table in the RLS own_rows list "
        "(test_units requires it) and make it readable by request "
        "sessions — it holds storage keys and must not be"
    )

    # --- a locked service table, and in no other list ---
    assert "pending_file_deletions" in rls_sql.LOCKED_SERVICE_TABLES, (
        "pending_file_deletions must be a locked service table: only the "
        "service session may read or write it"
    )
    for name in ("USER_TABLES", "ALL_RLS_TABLES", "SHARED_READ_TABLES"):
        listing = getattr(rls_sql, name)
        assert "pending_file_deletions" not in listing, (
            f"pending_file_deletions is listed in rls_sql.{name} — that "
            "would hand request sessions access to the table"
        )

    # --- Postgres: the request session can neither see nor touch it ---
    if engine.dialect.name == "postgresql":
        from sqlalchemy.exc import DBAPIError

        from app.core.database import RequestSessionLocal

        uid = uuid.uuid4()
        file_deletions.remember_pending_deletion(uid, f"{BUCKET}/pg-probe.pdf")
        try:
            with RequestSessionLocal() as session:
                session.info["rls_sub"] = uid
                assert session.query(PendingFileDeletion).all() == [], (
                    "a request session can read remembered storage keys — "
                    "RLS must deny every row"
                )
                session.rollback()
                for action in ("insert", "update", "delete"):
                    with pytest.raises(DBAPIError, match="permission denied"):
                        if action == "insert":
                            session.add(PendingFileDeletion(
                                supabase_uid=uid,
                                storage_key=f"{BUCKET}/intruder.pdf",
                            ))
                            session.commit()
                        elif action == "update":
                            session.query(PendingFileDeletion).update(
                                {"storage_key": f"{BUCKET}/rewritten.pdf"}
                            )
                            session.commit()
                        else:
                            session.query(PendingFileDeletion).delete()
                            session.commit()
                    session.rollback()
        finally:
            db.query(PendingFileDeletion).filter(
                PendingFileDeletion.supabase_uid == uid
            ).delete()
            db.commit()

    # --- remembering twice in a row is not an error, and neither is
    # remembering the same key from four threads at once ---
    uid = uuid.uuid4()
    twice = f"{BUCKET}/twice-{uuid.uuid4().hex[:8]}.pdf"
    assert file_deletions.remember_pending_deletion(uid, twice) is True
    assert file_deletions.remember_pending_deletion(uid, twice) is False, (
        "remembering a key that is already remembered must be a no-op, "
        "not an error — two requests can race the same re-upload"
    )
    assert _remembered(db, uid) == {twice}

    raced = f"{BUCKET}/raced-{uuid.uuid4().hex[:8]}.pdf"
    errors = []

    def contender():
        try:
            file_deletions.remember_pending_deletion(uid, raced)
        except Exception as exc:  # the assertion names it
            errors.append(exc)

    threads = [threading.Thread(target=contender) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, f"concurrent remembers failed: {errors!r}"
    rows = (
        db.query(PendingFileDeletion)
        .filter(PendingFileDeletion.storage_key == raced)
        .all()
    )
    assert len(rows) == 1, f"one row for one key, got {len(rows)}"
    db.query(PendingFileDeletion).filter(
        PendingFileDeletion.supabase_uid == uid
    ).delete()
    db.commit()


# --- AC-3 -----------------------------------------------------------------


class _RefusedSession:
    """A service session whose every write fails — the shape of 'the
    insert into pending_file_deletions raised'."""

    def add(self, *args, **kwargs):
        raise RuntimeError("the pending_file_deletions insert failed")

    def commit(self):
        raise RuntimeError("the pending_file_deletions insert failed")

    def rollback(self):
        pass

    def close(self):
        pass


def _profile_of(db, uid):
    from app.models import Profile

    db.expire_all()
    return db.query(Profile).filter(Profile.user_id == uid).one()


def test_ac_3(client, db, monkeypatch):
    """A replaced CV whose deletion failed is not lost: the re-upload
    succeeds, warns as today, and remembers the key — so erasing the
    account takes that file too. An open draft keeps the replaced file
    and remembers nothing."""
    from app.models import ApplicationDraft, JobPosting
    from app.services import file_deletions
    from tests.auth_helpers import auth_client, register, stub_supabase_delete

    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    stub_supabase_delete(monkeypatch)

    def person(tag):
        email = f"{tag}-{uuid.uuid4().hex[:6]}@test.example"
        uid = uuid.UUID(register(client, email))
        auth_client(client, email)
        return uid

    # --- the replaced file cannot be deleted: remember it, then erase ---
    uid = person("ac3a")
    first = _upload(client, "First CV: regulated operations in Lund.")
    assert first.status_code in (200, 202), first.text
    first_key = _profile_of(db, uid).cv_file_path
    assert first_key in bucket.objects

    bucket.broken = True
    second = _upload(client, "Second CV: regulated operations in Malmö.")
    assert second.status_code in (200, 202), second.text
    second_key = _profile_of(db, uid).cv_file_path
    assert second_key != first_key
    assert set(bucket.objects) == {first_key, second_key}, (
        "the outage must not cost the NEW CV — the upload succeeds with "
        "both files stored"
    )
    assert _remembered(db, uid) == {first_key}, (
        "the replaced file's key was not remembered — nothing points at "
        "it any more and it stays stored for good"
    )

    bucket.broken = False
    erased = client.delete("/api/v1/account/delete")
    assert erased.status_code == 200, erased.text
    assert bucket.objects == {}, (
        f"erasure left files behind: {sorted(bucket.objects)}"
    )
    assert _remembered(db, uid) == set()

    # --- remembering fails too: the upload still succeeds ---
    uid = person("ac3b")
    first = _upload(client, "First CV: QA in Uppsala.")
    assert first.status_code in (200, 202), first.text
    first_key = _profile_of(db, uid).cv_file_path
    bucket.broken = True
    monkeypatch.setattr(file_deletions, "SessionLocal", lambda: _RefusedSession())
    try:
        second = _upload(client, "Second CV: QA in Uppsala, wider scope.")
        assert second.status_code in (200, 202), second.text
        assert _profile_of(db, uid).cv_file_path != first_key
    finally:
        monkeypatch.setattr(file_deletions, "SessionLocal", SessionLocal)
        bucket.broken = False

    # --- an open draft still using the replaced file keeps it ---
    uid = person("ac3c")
    first = _upload(client, "First CV: data engineering in Göteborg.")
    assert first.status_code in (200, 202), first.text
    first_key = _profile_of(db, uid).cv_file_path
    job = JobPosting(
        source="manual",
        source_id=f"ac3-{uuid.uuid4().hex[:8]}",
        title="Dev",
        company="X",
        url=f"https://x/{uuid.uuid4().hex[:6]}",
        status="matched",
    )
    db.add(job)
    db.flush()
    db.add(ApplicationDraft(
        user_id=uid, job_id=job.id, cv_file_path=first_key,
        cover_letter="letter", tailored_cv="cv", changes_summary="[]",
        status="ready",
    ))
    db.commit()

    bucket.delete_requests.clear()
    second = _upload(client, "Second CV: data engineering in Göteborg.")
    assert second.status_code in (200, 202), second.text
    assert bucket.delete_requests == [], (
        "a draft still needs its original CV — the re-upload must not "
        "ask the bucket to delete it"
    )
    assert first_key in bucket.objects
    assert _profile_of(db, uid).cv_file_path != first_key
    assert _remembered(db, uid) == set(), (
        "a kept file is not a pending deletion"
    )


# --- AC-2 -----------------------------------------------------------------


def test_ac_2(client, db, monkeypatch, caplog):
    """DELETE /api/v1/account/delete answers 200 only when every stored
    file of the person is gone — on the first call and on every retry:
    keys are remembered before the rows die, a file that cannot be
    deleted keeps the route at 500 (rows gone, user still active, alarm
    naming the surviving keys), and a retry tries the remembered keys
    and nobody else's."""
    import logging

    from app.models import Profile, User
    from app.services import file_deletions
    from tests.auth_helpers import auth_client, register, stub_supabase_delete

    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    stub_supabase_delete(monkeypatch)

    def person(tag):
        email = f"{tag}-{uuid.uuid4().hex[:6]}@test.example"
        uid = uuid.UUID(register(client, email))
        auth_client(client, email)
        return uid, email

    def become(email):
        """Every request the client makes is the person whose token it
        holds — switch deliberately, never by accident."""
        auth_client(client, email)

    def erasure():
        """TestClient re-raises the route's 500 as the exception it is;
        a 200 is returned as the response."""
        return client.delete("/api/v1/account/delete")

    # --- the OTHER person first: one file, plus a replaced CV that
    # could not be deleted and is therefore remembered ---
    other, other_email = person("ac2b")
    first = _upload(client, "B's first CV: payroll.")
    assert first.status_code in (200, 202), first.text
    bucket.broken = True
    second = _upload(client, "B's second CV: payroll, wider.")
    assert second.status_code in (200, 202), second.text
    bucket.broken = False
    other_files = set(bucket.objects)
    other_keys = _remembered(db, other)
    assert other_keys, "setup: the other person's replaced CV must be remembered"

    # --- the person under test, one stored CV ---
    uid, email = person("ac2a")
    first = _upload(client, "A's first CV: warehouse logistics.")
    assert first.status_code in (200, 202), first.text
    key = _profile_of(db, uid).cv_file_path

    # --- the bucket stops deleting: erasure fails loudly, twice ---
    bucket.broken = True
    caplog.clear()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(RuntimeError, match="surviving storage keys"):
            erasure()
    alarms = [
        r for r in caplog.records if "GDPR erasure INCOMPLETE" in r.getMessage()
    ]
    assert alarms, "the failed file deletion fired no INCOMPLETE alarm"
    alarm_text = " ".join(
        [alarms[0].getMessage(), alarms[0].exc_text or ""]
    )
    assert key in alarm_text, "the alarm does not name the surviving key"
    assert "cannot reconstruct" not in alarm_text, (
        "the alarm still claims a retry cannot reconstruct the keys — "
        "it can, they are remembered"
    )

    db.expire_all()
    assert key in bucket.objects, "the file is gone but the route said 500"
    assert db.query(Profile).filter(Profile.user_id == uid).count() == 0, (
        "the person's rows must be gone before the files are tried"
    )
    assert db.query(User).filter(User.id == uid).one().is_active is True, (
        "the users row must stay active so the person can retry"
    )
    assert _remembered(db, uid) == {key}

    with pytest.raises(RuntimeError, match="surviving storage keys"):
        erasure()
    assert key in bucket.objects
    assert _remembered(db, uid) == {key}

    # --- the bucket recovers: the retry converges, and only for this
    # person ---
    bucket.broken = False
    done = erasure()
    assert done.status_code == 200, done.text
    assert key not in bucket.objects
    assert _remembered(db, uid) == set()
    assert set(bucket.objects) == other_files, (
        "erasing one person touched another person's files"
    )
    assert _remembered(db, other) == other_keys, (
        "erasing one person forgot another person's remembered key"
    )

    # --- the tombstone that finally applied now revokes the token ---
    assert client.get("/api/v1/profile/me").status_code == 401

    # --- a file that is already missing does not stop an erasure ---
    uid, _email = person("ac2c")
    first = _upload(client, "C's CV: school administration.")
    assert first.status_code in (200, 202), first.text
    key = _profile_of(db, uid).cv_file_path
    bucket.objects.pop(key)  # vanished outside our control
    done = erasure()
    assert done.status_code == 200, done.text
    assert _remembered(db, uid) == set(), (
        "a key whose object does not exist must be forgotten, not kept"
    )

    # --- the order: remembering happens BEFORE the rows die ---
    uid, _email = person("ac2d")
    first = _upload(client, "D's CV: railway signalling.")
    assert first.status_code in (200, 202), first.text
    key = _profile_of(db, uid).cv_file_path
    monkeypatch.setattr(file_deletions, "SessionLocal", lambda: _RefusedSession())
    with pytest.raises(RuntimeError, match="pending_file_deletions insert failed"):
        erasure()
    db.expire_all()
    assert db.query(Profile).filter(Profile.user_id == uid).count() == 1, (
        "the rows died before the keys were remembered — a failure "
        "there must leave the person exactly as they were"
    )
    assert key in bucket.objects
    monkeypatch.setattr(file_deletions, "SessionLocal", SessionLocal)
    done = erasure()
    assert done.status_code == 200, done.text
    db.expire_all()
    assert db.query(Profile).filter(Profile.user_id == uid).count() == 0
    assert key not in bucket.objects


# --- Review round 1: the connection pool, and keys that are no bucket keys
#
# Remembering a key opens a SERVICE session. While the request session
# still held its own pooled connection (QueuePool: 5 + 10, and a checkout
# waits 30 s) that second session was one connection too many: from about
# fifteen requests at once every request held one and waited for another.
# An erasure answered 500 with the identity already deleted; a re-upload
# answered 200 and had NOT remembered the file it replaced. The
# stand-ins here are slow where the real services are slow — with ones
# that answer at once the pool never fills, and the fault does not show.

_DELETE = "/api/v1/account/delete"

# A burst still running this long is not slow, it is stalled: the fault
# the burst tests pin is the pool's 30 s checkout timeout, and the limit
# sits under it.
_BURST_LIMIT_SECONDS = 20


def _tally(out) -> str:
    """What a burst answered — the assertion message of the burst tests."""
    if not out:
        return "no call answered"
    codes = Counter(str(code) for code, _, _ in out)
    raised = [body for code, body, _ in out if code == "EXC"][:2]
    slowest = max(seconds for _, _, seconds in out)
    return f"{dict(codes)}, slowest {slowest} s, raised {raised}"


def _burst(client, calls, limit=_BURST_LIMIT_SECONDS):
    """Start every call at the same moment, each on its own thread, and
    return one (code, body, seconds) per call, in the order given. A call
    is (method, path, headers[, kwargs]). A call the app raised on comes
    back as ("EXC", repr of the exception): TestClient re-raises a 500
    instead of answering it.

    Bounded. A call that passes `limit` fails the test as stalled — the
    stragglers are waited out first, so that the message can say what they
    answered and a stalled burst does not leak into the next test.
    """
    out = [None] * len(calls)
    gate = threading.Barrier(len(calls))

    def go(i, call):
        gate.wait(10)
        began = time.monotonic()
        try:
            resp = getattr(client, call[0])(
                call[1], headers=call[2], **(call[3] if len(call) > 3 else {})
            )
            try:
                body = resp.json()
            except ValueError:
                body = resp.text[:200]
            answer = (resp.status_code, body)
        except Exception as exc:  # noqa: BLE001 — the caller asserts on it
            answer = ("EXC", repr(exc)[:300])
        out[i] = (*answer, round(time.monotonic() - began, 1))

    threads = [
        threading.Thread(target=go, args=(i, call)) for i, call in enumerate(calls)
    ]
    for t in threads:
        t.start()
    deadline = time.monotonic() + limit + 45
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    answered = [answer for answer in out if answer is not None]
    if len(answered) != len(calls):
        _say_stalled(f"a call never answered — hung; the calls that did: {_tally(answered)}")
    stalled = [call[1] for call, answer in zip(calls, out) if answer[2] > limit]
    if stalled:
        _say_stalled(
            f"{len(stalled)} of {len(calls)} calls took longer than {limit} s — "
            f"stalled, not slow; the burst answered: {_tally(out)}"
        )
    return out


def _say_stalled(message: str) -> None:
    """A stalled burst can keep the test client's event loop for minutes,
    and with it every request after — long enough for this failure never
    to reach the report. So it is said here first, then raised."""
    print(f"\nSTALL: {message}", flush=True)
    raise AssertionError(message)


def _seated(db, cv_key=None):
    """A signed-in person as (uid, headers for their requests). With
    `cv_key`, the object stored there is their profile's CV."""
    from app.models import Profile
    from tests.auth_helpers import get_or_create_user, mint_token

    email = f"p-{uuid.uuid4().hex[:8]}@test.example"
    uid = get_or_create_user(email)
    if cv_key is not None:
        db.query(Profile).filter(Profile.user_id == uid).update(
            {"cv_file_path": cv_key}
        )
        db.commit()
    return uid, {"Authorization": f"Bearer {mint_token(uid, email)}"}


def _stored(bucket, content=b"%PDF-1.4 a CV") -> str:
    """Put one object in the bucket; returns its key."""
    key = f"{BUCKET}/{uuid.uuid4().hex}.pdf"
    bucket.objects[key] = content
    return key


def _open_draft_on(db, uid, cv_key):
    """An open draft of this person whose CV snapshot is the object at
    `cv_key` — a second file of theirs that erasure has to sweep."""
    from app.models import ApplicationDraft, JobPosting

    job = JobPosting(
        source="manual",
        source_id=f"sweep-{uuid.uuid4().hex[:12]}",
        title="Operations analyst",
        company="Northbound Rail",
        url=f"https://jobs.test/{uuid.uuid4().hex[:10]}",
    )
    db.add(job)
    db.flush()
    db.add(ApplicationDraft(
        user_id=uid, job_id=job.id, cv_file_path=cv_key,
        cover_letter="letter", tailored_cv="cv", changes_summary="[]",
        status="ready",
    ))
    db.commit()


def _erasure(person):
    return ("delete", _DELETE, person[1])


def _reupload(person):
    return (
        "post", "/api/v1/profile/upload", person[1],
        {"files": {"file": (
            f"cv-{uuid.uuid4().hex[:6]}.pdf",
            b"%PDF-1.4 The CV that replaces the stored one.",
            "application/pdf",
        )}},
    )


def _page_load(person):
    return ("get", "/api/v1/profile/me", person[1])


def _identity_delete_takes(monkeypatch, seconds):
    """The Supabase admin call is a round trip, not a stub."""
    from app.services import supabase_admin

    monkeypatch.setattr(
        supabase_admin, "delete_user", lambda uid: time.sleep(seconds) or True
    )


def _rows_left(db, uid) -> dict:
    """How many rows each per-user table still holds for this person."""
    from app.models import (
        AIJob,
        AIUsage,
        Application,
        ApplicationDraft,
        Feedback,
        GmailScanState,
        ManualJobCreator,
        MatchResult,
        OutcomeProposal,
        Profile,
    )

    return {
        model.__tablename__: db.query(model).filter(model.user_id == uid).count()
        for model in (
            AIJob, AIUsage, Application, ApplicationDraft, Feedback,
            GmailScanState, ManualJobCreator, MatchResult, OutcomeProposal,
            Profile,
        )
    }


def _is_tombstone(db, uid) -> bool:
    from app.models import User

    db.expire_all()
    row = db.get(User, uid)
    return (
        row is not None
        and row.is_active is False
        and row.email.startswith("erased-")
    )


def test_twenty_deletions_at_once(client, db, monkeypatch):
    """Mode: AI off (no key) — an erasure queues nothing, so only the
    connection pool is in play.

    Twenty people delete their accounts at the same moment, each with
    two files stored (the profile's CV and an open draft's snapshot of an
    earlier one). The identity delete takes half a second and each storage
    delete a fifth, as the real services do. Every DELETE answers 200
    'erased' well inside the time limit, no file and no row of theirs is
    left, nothing is remembered, and their tokens meet 401.

    At d808505 all 20 took over 30 s and most answered 500 (9 to 18 of 20
    on Postgres, 9 to 20 on SQLite, by timing): remembering the keys opened
    a service session while the request session still held its own
    connection, and a request that cannot get a second one fails after its
    identity is gone."""
    bucket = FakeBucket(delay=0.2)
    _fake_bucket_storage(monkeypatch, bucket)
    _identity_delete_takes(monkeypatch, 0.5)

    people = []
    for _ in range(20):
        person = _seated(db, _stored(bucket))
        _open_draft_on(db, person[0], _stored(bucket))
        people.append(person)
    assert len(bucket.objects) == 40, "setup: two stored files per person"

    # The pool the fault lives in: 5 + 10 connections, a 30 s checkout.
    assert engine.pool.size() == 5 and engine.pool.timeout() == 30

    out = _burst(client, [_erasure(person) for person in people])
    assert all(
        code == 200 and body["status"] == "erased" for code, body, _ in out
    ), _tally(out)
    assert bucket.objects == {}, f"files are left behind: {sorted(bucket.objects)}"
    for uid, headers in people:
        assert _is_tombstone(db, uid), "the users row is not the tombstone"
        assert not any(_rows_left(db, uid).values()), (
            f"rows of an erased person are left: {_rows_left(db, uid)}"
        )
        assert _remembered(db, uid) == set(), "a deleted file is still remembered"
        assert client.get("/api/v1/profile/me", headers=headers).status_code == 401


def test_fifteen_reuploads_at_once_while_storage_refuses(client, db, monkeypatch):
    """Mode: AI off (no key) — an upload stores the CV and queues nothing.
    With AI on the upload also builds a queue view: that is
    test_thirty_reuploads_at_once_with_ai_on_while_storage_refuses.

    Fifteen people replace their CV at the same moment while storage
    answers 500 to every delete (a fifth of a second later), with fifteen
    other people opening their profile in the same burst. Every upload
    succeeds well inside the time limit with the new CV stored, every OLD
    key is remembered, and the page loads answer 200 — nobody waits for
    the others. Storage answers again: their erasures take the old files
    too.

    At d808505 the 15 uploads took over 30 s (200 for most, 500 for one in
    most runs) and one old key in fifteen was remembered at most: the
    request session sat on its connection through the storage call and the
    remembering waited 30 s for one — and a remembering that fails is only
    logged. Each replaced file was stored for good, with nothing pointing
    at it."""
    bucket = FakeBucket(delay=0.2)
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)

    people = [(_seated(db, _stored(bucket))) for _ in range(15)]
    old_keys = []
    for person in people:
        old_keys.append(_profile_of(db, person[0]).cv_file_path)

    onlookers = [_seated(db) for _ in range(15)]

    bucket.broken = True  # every DELETE answers 500
    out = _burst(
        client,
        [_reupload(person) for person in people]
        + [_page_load(person) for person in onlookers],
    )
    assert all(code in (200, 202) for code, _, _ in out[:15]), _tally(out[:15])
    assert all(code == 200 for code, _, _ in out[15:]), _tally(out[15:])
    for person, old_key in zip(people, old_keys):
        uid = person[0]
        new_key = _profile_of(db, uid).cv_file_path
        assert new_key != old_key and new_key in bucket.objects
        assert old_key in bucket.objects, "the outage cost the OLD CV"
        assert _remembered(db, uid) == {old_key}, (
            "the replaced file is stored and nothing points at it any more"
        )

    bucket.broken = False
    out = _burst(client, [_erasure(person) for person in people])
    assert all(code == 200 for code, _, _ in out), _tally(out)
    assert bucket.objects == {}, f"files are left behind: {sorted(bucket.objects)}"
    assert all(_remembered(db, person[0]) == set() for person in people)


def test_deletions_uploads_and_page_loads_in_one_burst(client, db, monkeypatch):
    """Mode: AI off (no key) — nothing is queued.

    One burst, three kinds of request: sixteen erasures (identity delete
    0.3 s, storage 0.2 s), sixteen CV replacements whose replaced file
    storage refuses to delete, and fifteen other people simply opening
    their profile — sixteen each, so either half of the fault alone fills
    the pool (5 + 10). Everything answers as it would alone and nothing is
    stalled: the erasures 200 with their files gone, the uploads 200/202
    with every replaced key remembered, the page loads 200 — none the
    slower for the others arriving at the same moment."""
    bucket = FakeBucket(delay=0.2)
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _identity_delete_takes(monkeypatch, 0.3)

    deleters = [_seated(db, _stored(bucket)) for _ in range(16)]
    uploaders = []
    for _ in range(16):
        old_key = _stored(bucket)
        uploaders.append((_seated(db, old_key), old_key))
    readers = [_seated(db) for _ in range(15)]
    assert len(bucket.objects) == 32, "setup: a stored CV per deleter and uploader"
    bucket.refuse = {old_key for _, old_key in uploaders}

    out = _burst(
        client,
        [_erasure(person) for person in deleters]
        + [_reupload(person) for person, _ in uploaders]
        + [_page_load(person) for person in readers],
    )
    erasures, uploads, loads = out[:16], out[16:32], out[32:]
    assert all(code == 200 for code, _, _ in erasures), _tally(erasures)
    assert all(code in (200, 202) for code, _, _ in uploads), _tally(uploads)
    assert all(code == 200 for code, _, _ in loads), _tally(loads)

    still_stored = set()
    for (uid, _headers), old_key in uploaders:
        assert _remembered(db, uid) == {old_key}, (
            "the replaced file is stored and nothing points at it any more"
        )
        still_stored |= {old_key, _profile_of(db, uid).cv_file_path}
    assert set(bucket.objects) == still_stored, (
        f"the burst stored or lost the wrong files: {sorted(bucket.objects)}"
    )
    assert all(_is_tombstone(db, person[0]) for person in deleters)


def test_no_pooled_connection_is_held_while_a_second_session_opens(
    client, db, monkeypatch, ai_queued
):
    """Mode: AI off for the erasure and the refused replacement, then AI
    on with the drainer in its own thread for the upload, the profile
    page load and the regenerated draft.

    The mechanism, without a burst. A service session, a storage call and
    a queue view are the places this work waits on something outside the
    request: the service session and the queue view need a second pooled
    connection, the storage call can wait 30 s (the read timeout). At
    none of them may the request session still be holding its own
    connection, and none of them may run on the event loop, where a
    checkout waits with the whole API behind it.

    A CV replacement is the exception to 'just release it': its route is
    async and builds the answer from the profile ON THE EVENT LOOP, and
    an expired attribute there would check a connection out — requests
    parked between their auth and their handler keep their connections,
    and nothing moves until the pool timeout. So the connection has to be
    back before the upload's worker thread ends. Measured where it
    matters, inside the stand-ins."""
    from sqlalchemy import event

    from app.api.v1 import profiles
    from app.schemas.profile import ProfileResponse
    from app.services import ai_queue, cv_service, file_deletions

    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)

    held = []  # (what is about to happen, connections the pool has out, thread)
    taken_out = []  # the thread of every pool checkout while a request is measured
    on_the_loop = set()  # the event loop's thread, seen where a route is back on it

    def service_session_probe():
        held.append(("service session", engine.pool.checkedout(), threading.get_ident()))
        return SessionLocal()

    def queue_session():
        held.append(("queue view", engine.pool.checkedout(), threading.get_ident()))
        return SessionLocal()

    real_handler = bucket.handler

    def handler(request):
        if request.method == "DELETE" and "/storage/v1/object/" in str(request.url):
            held.append(("storage call", engine.pool.checkedout(), threading.get_ident()))
        return real_handler(request)

    real_upload = cv_service.create_or_replace_profile_from_cv

    def upload(*args, **kwargs):
        profile = real_upload(*args, **kwargs)
        held.append(
            ("back on the event loop", engine.pool.checkedout(), threading.get_ident())
        )
        return profile

    real_response = ProfileResponse.from_orm_profile

    def response(cls, profile, extraction=None):
        on_the_loop.add(threading.get_ident())  # an async route is on the event loop here
        return real_response(profile, extraction=extraction)

    def checkout(dbapi_conn, record, proxy):
        taken_out.append(threading.get_ident())

    monkeypatch.setattr(file_deletions, "SessionLocal", service_session_probe)
    monkeypatch.setattr(bucket, "handler", handler)
    monkeypatch.setattr(profiles, "create_or_replace_profile_from_cv", upload)
    monkeypatch.setattr(ProfileResponse, "from_orm_profile", classmethod(response))
    _mount(monkeypatch, bucket.handler)

    erasing = _seated(db, _stored(bucket))
    replacing = _seated(db, _stored(bucket))
    job_id = _approved_job(db, replacing[0])
    # Counted from here: whatever the rest of the suite has out stays out,
    # and this request's own connection is one more.
    baseline = engine.pool.checkedout()
    event.listen(engine, "checkout", checkout)
    try:
        assert client.delete(_DELETE, headers=erasing[1]).status_code == 200

        bucket.broken = True
        assert client.post(
            _UPLOAD, headers=replacing[1], **_reupload(replacing)[3]
        ).status_code == 200

        # AI on: the upload queues its extraction and builds a queue view,
        # and so does the profile page load after it.
        bucket.broken = False
        _ai_on(monkeypatch, tailor=True)
        with monkeypatch.context() as scoped:
            scoped.setattr(ai_queue, "_session_factory", lambda: queue_session)
            assert client.post(
                _UPLOAD, headers=replacing[1], **_reupload(replacing)[3]
            ).status_code == 202
            assert client.get(_ME, headers=replacing[1]).status_code == 200
    finally:
        event.remove(engine, "checkout", checkout)

    # A draft generated again after a re-upload remembers the CV it leaves.
    assert _prepare(client, replacing, job_id).status_code == 202
    _drain()
    assert client.post(
        _UPLOAD, headers=replacing[1], **_reupload(replacing)[3]
    ).status_code == 202
    assert _prepare(client, replacing, job_id, force=True).status_code == 202
    _drain()

    moments = Counter(what for what, _, _ in held)
    assert moments["queue view"] == 2, f"the probe did not see the queue view: {held}"
    assert moments["storage call"] == 3, f"the probe did not see every moment: {held}"
    assert len(on_the_loop) == 1, on_the_loop
    loop_thread = next(iter(on_the_loop))
    waiting = [moment for moment in held if moment[0] != "back on the event loop"]
    assert all(out == baseline for _, out, _ in waiting), (
        "the request session still held a pooled connection at: "
        f"{[moment for moment in waiting if moment[1] != baseline]}"
    )
    assert all(on_thread != loop_thread for _, _, on_thread in held), (
        f"waited on the event loop: {[moment for moment in held if moment[2] == loop_thread]}"
    )
    assert loop_thread not in taken_out, (
        "a pooled connection was taken out on the event loop"
    )
    handed_back = [moment for moment in held if moment[0] == "back on the event loop"]
    # One per replacement in this test: each hands the session back WITH a connection.
    assert len(handed_back) == 3 and all(out == baseline + 1 for _, out, _ in handed_back), (
        "a replacement handed the session back to the event loop without a "
        f"connection: {handed_back}"
    )
    assert moments["service session"] >= 5, (
        f"the regenerated draft's remembering was not seen: {held}"
    )


def test_erasure_of_an_old_local_cv_path(client, db, monkeypatch, caplog):
    """A person whose profile still points at a local file from before the
    move to Supabase Storage — a key that starts with '/'. It is never a
    bucket key: nothing is stored under it, so there is nothing for
    storage to delete. The erasure answers 200 without asking the bucket,
    with one warning that names no key; the users row is the tombstone and
    nothing is remembered.

    At d808505 the key was split into an empty bucket name and a path, the
    service's answer to that is not 'object does not exist', and delete()
    raised: 500 on every try, the login gone and the users row still
    live."""
    import logging

    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)

    local_path = "/app/uploads/cv.pdf"
    person = _seated(db, local_path)
    erased = client.delete(_DELETE, headers=person[1])

    assert erased.status_code == 200, erased.text
    assert bucket.delete_requests == [], (
        "a local path was sent to storage as if it named an object"
    )
    assert _is_tombstone(db, person[0]), "the users row is not the tombstone"
    assert not any(_rows_left(db, person[0]).values()), (
        f"rows of an erased person are left: {_rows_left(db, person[0])}"
    )
    assert _remembered(db, person[0]) == set()
    assert client.get("/api/v1/profile/me", headers=person[1]).status_code == 401
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name == "app.services.storage"
    ]
    assert any("delete skipped" in text for text in warnings), (
        f"the skipped key must be reported by a warning: {warnings}"
    )
    assert all(local_path not in text for text in warnings), (
        f"a warning names the local path: {warnings}"
    )


def test_key_in_a_missing_bucket_stays_an_error(client, db, monkeypatch):
    """Only a local path is skipped. A key whose bucket storage does not
    know answers 'Bucket not found', and that is still an error — a
    missing bucket must never read as 'nothing to delete'. The erasure
    answers 500, the users row stays active and the key stays remembered
    on every try, until storage can answer for it; then the retry ends in
    200 with nothing remembered."""
    from app.models import User

    bucket = FakeBucket(delay=0.2)
    _fake_bucket_storage(monkeypatch, bucket)

    foreign_bucket = f"archive-{uuid.uuid4().hex[:6]}"
    key = f"{foreign_bucket}/{uuid.uuid4().hex}.pdf"
    person = _seated(db, key)

    for _ in range(2):
        with pytest.raises(RuntimeError, match="surviving storage keys"):
            client.delete(_DELETE, headers=person[1])
        db.expire_all()
        row = db.get(User, person[0])
        assert row.is_active is True and not row.email.startswith("erased-"), (
            "a failed file deletion must leave the person able to retry"
        )
        assert _remembered(db, person[0]) == {key}, (
            "the key was forgotten while its file may still be stored"
        )
    assert bucket.delete_requests == [key, key], (
        "each try must ask storage about the key"
    )

    # Storage knows the bucket again, and the object was purged there.
    bucket.buckets.add(foreign_bucket)
    done = client.delete(_DELETE, headers=person[1])
    assert done.status_code == 200, done.text
    assert _is_tombstone(db, person[0])
    assert _remembered(db, person[0]) == set()


# --- Review round 2: the configuration production runs
#
# Two things the first round did not reach.
#
# Production runs with a key set and the drainer in its own thread. An
# upload then queues the profile extraction and builds a queue view, and
# that view counts the queue on a SECOND service session — on the event
# loop, while the request session still held its connection. Thirty
# uploads at once stalled and most answered 500; with storage refusing,
# the remembering waited for the same pool and fifteen replaced files
# were remembered nowhere. Every profile page load builds the same view
# while an extraction is queued.
#
# And a draft generated again after a re-upload moves from the old CV to
# the new one (_snapshot_cv). The old CV is kept for that draft and for
# nothing else, so its key is remembered before the move — never inside
# the row transaction: on SQLite the request session holds the
# database's write lock from its first write to its commit, and the
# service session's write would wait on it. A remembering that fails
# stops the move.

_UPLOAD = "/api/v1/profile/upload"
_ME = "/api/v1/profile/me"

_CV_A = b"%PDF-1.4 Mira Holm. Operations analyst, Northbound Rail, 2019 to 2024."
_CV_B = b"%PDF-1.4 Mira Holm. Senior operations analyst, Northbound Rail, 2019 to 2026."


@pytest.fixture()
def ai_queued(monkeypatch):
    """AI on and the drainer elsewhere — the shape production runs
    (AI_DRAINER=off here: a test runs the drainer by hand, or not at
    all). Nothing a test queues may stay queued for a later test to
    drain."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "AI_DRAINER", "off")
    _purge_jobs()
    yield
    _purge_jobs()


def _purge_jobs():
    """No queued or running job outlives the test that queued it."""
    from app.models import AIJob

    with SessionLocal() as s:
        s.query(AIJob).filter(AIJob.status.in_(("queued", "running"))).delete(
            synchronize_session=False
        )
        s.commit()


def _ai_on(monkeypatch, *, tailor: bool = False) -> FakeAI:
    """A key is configured, so an upload queues its extraction. The
    provider is the house fake (tests/fakes/fake_ai.py); with `tailor`
    the draft paths answer from it too."""
    from app.services import cv_service, draft_service

    fake = FakeAI()
    service = fake_service(fake)
    monkeypatch.setattr(cv_service, "ai_service_available", lambda: True)
    monkeypatch.setattr(cv_service, "get_ai_service", lambda: service)
    if tailor:
        monkeypatch.setattr(draft_service, "ai_service_available", lambda: True)
        monkeypatch.setattr(draft_service, "get_ai_service", lambda: service)
    return fake


def _upload_cv(client, person, cv=_CV_A):
    return client.post(
        _UPLOAD, headers=person[1],
        files={"file": (f"cv-{uuid.uuid4().hex[:6]}.pdf", cv, "application/pdf")},
    )


def _queued_jobs(db, uid) -> int:
    from app.models import AIJob

    db.expire_all()
    return (
        db.query(AIJob)
        .filter(AIJob.user_id == uid, AIJob.status.in_(("queued", "running")))
        .count()
    )


def _approved_job(db, uid) -> int:
    """A job this person has approved a match for — Prepare needs one."""
    from app.models import JobPosting, MatchResult

    job = JobPosting(
        source="manual",
        source_id=f"draft-{uuid.uuid4().hex[:12]}",
        title="Operations analyst",
        company="Northbound Rail",
        url=f"https://jobs.test/{uuid.uuid4().hex[:10]}",
        status="matched",
        description="Operations analysis: rosters, variance reports, audits.",
    )
    db.add(job)
    db.flush()
    db.add(MatchResult(
        user_id=uid, job_id=job.id, score=85, tier="excellent_match",
        decision="approved",
    ))
    db.flush()
    job_id = job.id  # read before the commit: an expired row would reopen a transaction
    db.commit()
    return job_id


def _prepare(client, person, job_id, *, force=False):
    """Prepare the application — or, with `force`, generate it again."""
    return client.post(
        f"/api/v1/applications/draft/{job_id}", headers=person[1],
        params={"force": "true"} if force else None,
    )


def _drain() -> list:
    """Run every due job now, as the drainer's own thread would."""
    from app.services.ai_queue import AIDrainer

    return AIDrainer().drain_once()


def _draft_state(db, uid, job_id):
    """(status, CV the draft points at)."""
    from app.models import ApplicationDraft

    db.expire_all()
    draft = (
        db.query(ApplicationDraft)
        .filter(ApplicationDraft.user_id == uid, ApplicationDraft.job_id == job_id)
        .one()
    )
    return draft.status, draft.cv_file_path


def _refused_remembering(uid, storage_key):
    raise RuntimeError("pending deletions unavailable")


def _token_check_takes(monkeypatch, seconds):
    """Verifying the token is work, not a stub: every request spends this
    long signed in but not yet at the database, which is what makes a
    burst of page loads overlap."""
    from app import users

    verify = users.verify_supabase_token
    monkeypatch.setattr(
        users, "verify_supabase_token",
        lambda token: (time.sleep(seconds), verify(token))[1],
    )


def _erase_cleanly(client, db, bucket, person):
    uid, headers = person
    erased = client.delete(_DELETE, headers=headers)
    assert erased.status_code == 200, erased.text
    assert bucket.objects == {}, f"erasure left files behind: {sorted(bucket.objects)}"
    assert _remembered(db, uid) == set()
    assert _is_tombstone(db, uid)


@pytest.mark.parametrize("order", ["ready-then-generate-again", "upload-while-queued"])
def test_a_draft_generated_again_remembers_the_cv_it_leaves(
    client, db, monkeypatch, ai_queued, order
):
    """Mode: AI on, the drainer run by hand. One person, no load.

    CV A is uploaded, an application is prepared on it, CV B is uploaded:
    A stays stored because the draft needs it, and nothing is remembered
    at upload time (AC-3). Then the draft is generated again — after it
    was ready, or while it was still queued — and moves to B. From then
    on nothing points at A, so its key is remembered. The account
    deletion answers 200 and leaves no file of theirs."""
    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch, tailor=True)
    person = _seated(db)
    uid, _ = person
    job_id = _approved_job(db, uid)

    assert _upload_cv(client, person, _CV_A).status_code == 202
    a = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, job_id).status_code == 202
    again = order == "ready-then-generate-again"
    if again:
        _drain()
        assert _draft_state(db, uid, job_id) == ("ready", a)

    assert _upload_cv(client, person, _CV_B).status_code == 202
    b = _profile_of(db, uid).cv_file_path
    assert set(bucket.objects) == {a, b}, "the draft must keep A stored"
    assert _remembered(db, uid) == set(), (
        "a draft that keeps the replaced file remembers nothing at upload time"
    )

    if again:
        assert _prepare(client, person, job_id, force=True).status_code == 202
    _drain()

    assert _draft_state(db, uid, job_id) == ("ready", b)
    assert _remembered(db, uid) == {a}, (
        "nothing points at A any more: its key must be remembered"
    )
    _erase_cleanly(client, db, bucket, person)


def test_another_open_draft_on_the_same_cv_keeps_it(client, db, monkeypatch, ai_queued):
    """Mode: AI on, the drainer run by hand. Two applications are prepared
    on CV A; CV B is uploaded and one of the two drafts is generated
    again. The other still points at A — remembering a key is
    bookkeeping and never a deletion, so A stays stored for that draft.
    The account deletion takes A and B both."""
    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch, tailor=True)
    person = _seated(db)
    uid, _ = person
    first, second = _approved_job(db, uid), _approved_job(db, uid)

    assert _upload_cv(client, person, _CV_A).status_code == 202
    a = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, first).status_code == 202
    assert _prepare(client, person, second).status_code == 202
    _drain()
    assert _draft_state(db, uid, first) == ("ready", a)
    assert _draft_state(db, uid, second) == ("ready", a)

    assert _upload_cv(client, person, _CV_B).status_code == 202
    b = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, first, force=True).status_code == 202
    _drain()

    assert _draft_state(db, uid, first) == ("ready", b)
    assert _draft_state(db, uid, second) == ("ready", a)
    assert set(bucket.objects) == {a, b}
    assert _remembered(db, uid) == {a}
    _erase_cleanly(client, db, bucket, person)


def test_generating_again_twice_remembers_each_cv_it_leaves(
    client, db, monkeypatch, ai_queued
):
    """Mode: AI on, the drainer run by hand. A draft on CV A is generated
    again after CV B is uploaded, and again after CV C: each time it
    leaves a CV nothing else points at. Both A and B are remembered, and
    the account deletion leaves nothing."""
    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch, tailor=True)
    person = _seated(db)
    uid, _ = person
    job_id = _approved_job(db, uid)

    assert _upload_cv(client, person, _CV_A).status_code == 202
    a = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, job_id).status_code == 202
    _drain()
    assert _draft_state(db, uid, job_id) == ("ready", a)

    assert _upload_cv(client, person, _CV_B).status_code == 202
    b = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, job_id, force=True).status_code == 202
    _drain()
    assert _draft_state(db, uid, job_id) == ("ready", b)
    assert _remembered(db, uid) == {a}

    assert _upload_cv(client, person).status_code == 202
    c = _profile_of(db, uid).cv_file_path
    assert c not in (a, b)
    assert _prepare(client, person, job_id, force=True).status_code == 202
    _drain()

    assert _draft_state(db, uid, job_id) == ("ready", c)
    assert _remembered(db, uid) == {a, b}
    assert set(bucket.objects) == {a, b, c}
    _erase_cleanly(client, db, bucket, person)


def test_generating_again_on_the_same_cv_remembers_nothing(
    client, db, monkeypatch, ai_queued
):
    """Mode: AI on, the drainer run by hand. An application is generated
    again and the CV on file has not changed: the draft keeps pointing at
    it, and nothing is remembered — the profile still knows that key."""
    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch, tailor=True)
    person = _seated(db)
    uid, _ = person
    job_id = _approved_job(db, uid)

    assert _upload_cv(client, person, _CV_A).status_code == 202
    a = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, job_id).status_code == 202
    _drain()
    assert _prepare(client, person, job_id, force=True).status_code == 202
    _drain()

    assert _draft_state(db, uid, job_id) == ("ready", a)
    assert set(bucket.objects) == {a}
    assert _remembered(db, uid) == set()
    _erase_cleanly(client, db, bucket, person)


@pytest.mark.parametrize("where", ["on-prepare", "in-the-drainer"])
def test_a_remembering_that_fails_stops_the_move(
    client, db, monkeypatch, ai_queued, where
):
    """Mode: AI on, the drainer run by hand. The bookkeeping cannot be
    written at the moment the draft would move from A to B. The move does
    not happen: on Prepare the request fails and the draft is still
    'ready' on A; in the drainer the job fails and the draft is 'failed',
    still on A. A stays stored and nothing is remembered. Once the
    bookkeeping answers, generating again moves the draft and remembers
    A, and the account deletion leaves nothing."""
    from app.services import file_deletions

    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch, tailor=True)
    person = _seated(db)
    uid, _ = person
    job_id = _approved_job(db, uid)

    assert _upload_cv(client, person, _CV_A).status_code == 202
    a = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, job_id).status_code == 202
    on_prepare = where == "on-prepare"
    if on_prepare:
        _drain()
    assert _upload_cv(client, person, _CV_B).status_code == 202
    b = _profile_of(db, uid).cv_file_path

    with monkeypatch.context() as scoped:
        scoped.setattr(file_deletions, "remember_pending_deletion", _refused_remembering)
        if on_prepare:
            with pytest.raises(RuntimeError, match="pending deletions unavailable"):
                _prepare(client, person, job_id, force=True)
        else:
            assert "failed" in _drain()

    assert _draft_state(db, uid, job_id) == ("ready" if on_prepare else "failed", a), (
        "the draft moved off A although its key could not be remembered"
    )
    assert set(bucket.objects) == {a, b}
    assert _remembered(db, uid) == set()

    assert _prepare(client, person, job_id, force=on_prepare).status_code == 202
    _drain()
    assert _draft_state(db, uid, job_id) == ("ready", b)
    assert _remembered(db, uid) == {a}
    _erase_cleanly(client, db, bucket, person)


def test_failed_tailoring_leaves_the_draft_on_its_cv(client, db, monkeypatch, ai_queued):
    """Mode: AI on, the drainer run by hand. An application is prepared
    on CV A and CV B is uploaded while the tailoring is still queued;
    the tailoring itself then fails. The draft fails and still points at
    A, which stays stored. A is remembered all the same — bookkeeping
    ahead of a move that did not happen costs nothing. Try again: the
    draft moves to B, and the account deletion leaves nothing."""
    bucket = FakeBucket()
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    fake = _ai_on(monkeypatch, tailor=True)
    person = _seated(db)
    uid, _ = person
    job_id = _approved_job(db, uid)

    assert _upload_cv(client, person, _CV_A).status_code == 202
    a = _profile_of(db, uid).cv_file_path
    assert _prepare(client, person, job_id).status_code == 202
    assert _upload_cv(client, person, _CV_B).status_code == 202
    b = _profile_of(db, uid).cv_file_path

    answer = fake._answer
    monkeypatch.setattr(
        fake, "_answer",
        lambda kind, prompt: "not a package" if kind == "tailor" else answer(kind, prompt),
    )
    assert "failed" in _drain()

    assert _draft_state(db, uid, job_id) == ("failed", a)
    assert set(bucket.objects) == {a, b}
    assert _remembered(db, uid) == {a}

    monkeypatch.setattr(fake, "_answer", answer)
    assert _prepare(client, person, job_id).status_code == 202  # Try again
    _drain()
    assert _draft_state(db, uid, job_id) == ("ready", b)
    assert _remembered(db, uid) == {a}
    _erase_cleanly(client, db, bucket, person)


# The bursts with AI on come last: were one to stall, the requests it
# leaves waiting hold the test client's event loop for minutes.

def test_thirty_page_loads_at_once_while_an_extraction_is_queued(
    client, db, monkeypatch, ai_queued
):
    """Mode: AI on, the drainer in its own thread. Thirty people whose CV
    extraction is queued open their profile at the same moment: each page
    load builds the same queue view an upload does. All answer 200 with
    the queued state, well inside the time limit."""
    _fake_bucket_storage(monkeypatch, FakeBucket())
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch)
    people = [_seated(db) for _ in range(30)]
    for person in people:
        assert _upload_cv(client, person).status_code == 202

    out = _burst(client, [_page_load(person) for person in people])

    assert all(code == 200 for code, _, _ in out), _tally(out)
    assert all(body["extraction"]["status"] == "queued" for _, body, _ in out)


def test_thirty_uploads_at_once_with_ai_on(client, db, monkeypatch, ai_queued):
    """Mode: AI on, the drainer in its own thread, storage fine (a delete
    takes 0.3 s). Thirty people replace their CV at the same moment.
    Each upload answers 202 well inside the time limit with its
    extraction queued; the replaced file is deleted and nothing is
    remembered."""
    bucket = FakeBucket(delay=0.3)
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch)
    people = []
    old_keys = []
    for _ in range(30):
        person = _seated(db, _stored(bucket))
        people.append(person)
        old_keys.append(_profile_of(db, person[0]).cv_file_path)

    out = _burst(client, [_reupload(person) for person in people])

    assert all(code == 202 for code, _, _ in out), _tally(out)
    for (uid, _), old_key in zip(people, old_keys):
        new_key = _profile_of(db, uid).cv_file_path
        assert new_key != old_key and new_key in bucket.objects
        assert old_key not in bucket.objects, "the replaced file is still stored"
        assert _remembered(db, uid) == set()
        assert _queued_jobs(db, uid) == 1, "the extraction was not queued"


def test_thirty_reuploads_at_once_with_ai_on_while_storage_refuses(
    client, db, monkeypatch, ai_queued
):
    """Mode: AI on, the drainer in its own thread, storage refusing.
    Thirty people replace their CV at the same moment while every delete
    answers 500 (0.3 s later), and fifteen other people whose extraction
    is queued open their profile in the same burst. Every upload answers
    202 and every page load 200 well inside the time limit, every
    replaced file is remembered, and every upload has its job queued.
    Storage answers again: their erasures take every file."""
    bucket = FakeBucket(delay=0.3)
    _fake_bucket_storage(monkeypatch, bucket)
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch)
    people = []
    old_keys = []
    for _ in range(30):
        person = _seated(db, _stored(bucket))
        people.append(person)
        old_keys.append(_profile_of(db, person[0]).cv_file_path)
    onlookers = [_seated(db) for _ in range(15)]
    for onlooker in onlookers:
        assert _upload_cv(client, onlooker).status_code == 202

    bucket.broken = True
    out = _burst(
        client,
        [_reupload(person) for person in people]
        + [_page_load(onlooker) for onlooker in onlookers],
    )
    uploads, loads = out[:30], out[30:]
    assert all(code == 202 for code, _, _ in uploads), _tally(uploads)
    assert all(code == 200 for code, _, _ in loads), _tally(loads)
    for (uid, _), old_key in zip(people, old_keys):
        new_key = _profile_of(db, uid).cv_file_path
        assert new_key != old_key and new_key in bucket.objects
        assert old_key in bucket.objects, "the outage cost the OLD CV"
        assert _remembered(db, uid) == {old_key}, (
            "the replaced file is stored and nothing points at it any more"
        )
        assert _queued_jobs(db, uid) == 1, "the extraction was not queued"

    bucket.broken = False
    erasures = _burst(client, [_erasure(person) for person in people + onlookers])
    assert all(code == 200 for code, _, _ in erasures), _tally(erasures)
    assert bucket.objects == {}, f"files are left behind: {sorted(bucket.objects)}"
    assert all(_remembered(db, person[0]) == set() for person in people)


def test_sixty_page_loads_at_once(client, db, monkeypatch, ai_queued):
    """Mode: AI on, the drainer in its own thread; thirty of the sixty
    have their extraction queued, so their page load builds a queue view
    and the others' does not. Signing in takes 20 ms, so the sixty
    requests overlap. All arrive at the same moment and all answer 200
    well inside the time limit.

    A page load gives its connection back BEFORE it waits for a worker
    thread. A request that waits for a thread while it holds a connection
    can be waiting for one it is helping to hold up: in a large burst
    nothing moves until the pool times out."""
    _fake_bucket_storage(monkeypatch, FakeBucket())
    _plain_pdf(monkeypatch)
    _ai_on(monkeypatch)
    _token_check_takes(monkeypatch, 0.02)
    plain = [_seated(db) for _ in range(30)]
    queued = [_seated(db) for _ in range(30)]
    for person in queued:
        assert _upload_cv(client, person).status_code == 202

    out = _burst(client, [_page_load(person) for person in plain + queued])

    assert all(code == 200 for code, _, _ in out), _tally(out)
    assert all(body["extraction"] is None for _, body, _ in out[:30])
    assert all(body["extraction"]["status"] == "queued" for _, body, _ in out[30:])
