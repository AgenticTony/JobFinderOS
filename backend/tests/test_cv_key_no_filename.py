"""Neither a stored CV's key nor any log line carries the uploaded file
name.

A CV file name is typically the person's own name ("Firstname_Lastname_CV
.pdf"), and the storage key leaked it twice over: the key itself was
"<8 hex>_<safe uploaded name>", and that key rides INFO storage lines,
erasure warnings and the operator alarm — so the name reached logs that
outlive the CV. Separately, cv_service logged the uploaded name verbatim
on every successful upload.

Two contract tests (module-level functions so the node ids are exactly
...::test_ac_1 and ...::test_ac_2):

  AC-1  _store_cv_file names the stored object "<uuid4().hex><ext>"
        (32 lowercase hex chars + extension) — no part of the uploaded
        file name in it. The extension is '.docx' when the uploaded name
        ends with .docx (case-insensitive), '.pdf' otherwise; the
        content-type choice and the second return value (the original
        safe name) are unchanged.
  AC-2  through the REAL upload endpoint, no log record at any level
        names the uploaded file name — on upload, on re-upload (replaced
        object deleted), and on an erasure whose CV object delete fails
        (the operator alarm path) — while Profile.cv_file_name stays the
        RAW uploaded name and the surviving storage key stays findable
        in the 'GDPR delete: CV removal failed' warning and the alarm's
        traceback.
"""

import re
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal, engine
from app.main import app
from app.models import Profile

#: The stored object name is exactly uuid4().hex (32 lowercase hex
#: characters) plus the extension — nothing else can be in it.
_HEX_KEY_RE = re.compile(r"^[0-9a-f]{32}\.(pdf|docx)$")


@pytest.fixture(scope="module")
def client():
    """Same shape as the other route suites: TestClient lifespan runs
    init_db (alembic owns the schema)."""
    with TestClient(app) as c:
        yield c
    engine.dispose()


@pytest.fixture()
def db():
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture(autouse=True)
def _fastapi_telemetry_logs_unconfigured(monkeypatch):
    """ENVIRONMENT SHIM (this venv only — not a behaviour under test).

    fastapi 0.143.3 + opentelemetry-api 1.46.0: 1.46.0 moved
    ProxyLoggerProvider to 'opentelemetry.logs._internal', but fastapi's
    _DEFERRED_PROVIDERS still lists the old path, so the telemetry
    middleware misreads the UNCONFIGURED proxy as a configured provider,
    enters its logs bridge and calls get_logger() with a signature
    1.46.0 no longer accepts — TypeError on EVERY request, before the
    route runs (130 pre-existing suite failures, base commit included).

    Handing the bridge a NoOpLoggerProvider is the state fastapi itself
    treats as 'unconfigured' (its own isinstance check): the middleware
    passes requests straight through. Monkeypatch restores the true
    global afterwards; nothing outside this test module is affected.
    """
    from opentelemetry.logs import _internal as otel_logs_internal

    monkeypatch.setattr(
        otel_logs_internal, "_LOGGER_PROVIDER",
        otel_logs_internal.NoOpLoggerProvider(),
    )


# --- AC-1 -----------------------------------------------------------------


def test_ac_1(monkeypatch):
    """The stored object's name is pure randomness + extension; the
    uploaded name survives only as the SECOND return value (the safe
    name callers keep for Profile.cv_file_name)."""
    from app.services import cv_service
    from app.services import storage as storage_mod

    saved: list[str] = []

    class FakeStorage:
        def save(self, name, content, mime):
            saved.append(name)
            return name

    monkeypatch.setattr(storage_mod, "get_storage", lambda: FakeStorage())

    key_pdf, safe_pdf = cv_service._store_cv_file(b"x", "Zoe Nolog CV.pdf")
    key_docx, safe_docx = cv_service._store_cv_file(b"x", "zoe.nolog.cv.DOCX")
    key_plain, safe_plain = cv_service._store_cv_file(b"x", "no-extension")

    # Each stored name is 32 lowercase hex chars + the right extension.
    cases = [
        (key_pdf, ".pdf"),    # not .docx -> pdf
        (key_docx, ".docx"),  # .DOCX (case-insensitive) -> docx
        (key_plain, ".pdf"),  # no extension -> pdf (the 'otherwise' arm)
    ]
    for key, ext in cases:
        m = _HEX_KEY_RE.match(key)
        assert m, (
            f"stored object name {key!r} is not '<32 lowercase hex chars>"
            f"<extension>' — a CV key must not carry any part of the "
            "uploaded file name (typically the person's own name)"
        )
        assert m.group(1) == ext.lstrip("."), (
            f"stored object name {key!r}: expected extension {ext}"
        )

    # No part of the uploaded name is in the key, in any case.
    for key in (key_pdf, key_docx, key_plain):
        low = key.lower()
        assert "zoe" not in low and "nolog" not in low, (
            f"stored object name {key!r} carries part of the uploaded "
            "file name"
        )

    # The names above are exactly what reached the storage backend.
    assert saved == [key_pdf, key_docx, key_plain]

    # The second return value is still the original SAFE name (spaces ->
    # underscores, path stripped) — callers use it for the attachment's
    # display name.
    assert safe_pdf == "Zoe_Nolog_CV.pdf"
    assert safe_docx == "zoe.nolog.cv.DOCX"
    assert safe_plain == "no-extension"


# --- AC-2 -----------------------------------------------------------------
#
# Through the REAL upload route (same route and auth helpers
# test_data_integrity.py uses, with the same FileService/AI monkeypatches
# its CV-upload tests apply — synthetic bytes otherwise fail text
# extraction and 400 before anything is logged), every logger is captured
# at DEBUG while a user uploads 'Zoe Nolog CV.pdf', re-uploads (the
# replaced object is deleted; cv_service logs that delete) and finally
# runs an erasure whose CV object delete FAILS (the operator alarm path).
#
# Every fixture string except the file name avoids the markers, so only
# the file name can trip the assertion.

#: The substrings that must reach NO log record, in any case. The third
#: is the safe-name form ('Zoe_Nolog_CV.pdf'); it is implied by the first
#: two but pinned exactly as the contract words it.
_MARKERS = ("zoe", "nolog", "zoe_nolog")


def test_ac_2(client, db, monkeypatch, tmp_path, caplog):
    import logging

    from app.services import cv_service
    from app.services import storage as storage_mod
    from app.services.file_service import FileService
    from app.services.storage import LocalStorage
    from tests.auth_helpers import auth_client, register

    # Neutral fixture strings only: the email (the test_data_integrity
    # pattern), the fake extraction text, the upload bytes and the fake
    # storage error all avoid the markers — the file name is the only
    # possible leak.
    email = f"cvkey-{uuid.uuid4().hex[:6]}@test.example"
    uid = uuid.UUID(register(client, email))
    auth_client(client, email)

    monkeypatch.setattr(FileService, "validate_pdf",
                        staticmethod(lambda c, max_size_mb=5: True))
    monkeypatch.setattr(FileService, "extract_text_from_pdf",
                        staticmethod(lambda c: "fixed extraction text"))
    monkeypatch.setattr(cv_service, "ai_service_available", lambda: False)
    monkeypatch.setattr(storage_mod, "_UPLOADS_DIR", tmp_path)

    caplog.set_level(logging.DEBUG)  # every logger, everything it says

    def upload():
        return client.post(
            "/api/v1/profile/upload",
            files={"file": ("Zoe Nolog CV.pdf", b"%PDF-1.6 neutral bytes",
                            "application/pdf")},
        )

    def profile_row():
        db.expire_all()
        return db.query(Profile).filter(Profile.user_id == uid).first()

    # -- upload 1: the profile keeps the RAW uploaded name -------------
    r1 = upload()
    assert r1.status_code == 200, r1.text
    assert profile_row().cv_file_name == "Zoe Nolog CV.pdf", (
        "Profile.cv_file_name must stay the RAW uploaded name (it is "
        "what the application attachment is called) — only the storage "
        "key is anonymised"
    )

    # -- upload 2: the replaced object is deleted (cv_service logs it) --
    r2 = upload()
    assert r2.status_code == 200, r2.text
    surviving_key = profile_row().cv_file_path
    assert surviving_key, "the profile must point at a stored CV object"

    # -- erasure whose CV object delete FAILS (the operator alarm) ------
    def refusing_delete(self, key):
        raise RuntimeError("storage backend refused the delete")

    monkeypatch.setattr(LocalStorage, "delete", refusing_delete)
    # The route logs critical + re-raises the RuntimeError naming the
    # surviving keys; catching it lets the test reach its assertions.
    with pytest.raises(RuntimeError):
        client.delete("/api/v1/account/delete")

    # 1) No record, at any level, names the uploaded file name — in its
    #    message OR its traceback text (a key echoed by an exception
    #    rides record.exc_text, which getMessage() does not include).
    def _record_text(r):
        return r.getMessage() + (r.exc_text or "")

    leaks = [
        (r.name, r.levelname, r.getMessage())
        for r in caplog.records
        if any(m in _record_text(r).lower() for m in _MARKERS)
    ]
    assert not leaks, (
        f"log records name the uploaded CV file name (typically the "
        f"person's own name): {leaks[:4]}"
    )

    # 2) The operator still finds the SURVIVING key where they always
    #    did: in the 'GDPR delete: CV removal failed' warning's own
    #    message, and in the critical alarm's traceback (exc_info=True
    #    carries the RuntimeError that names the surviving keys).
    removal_warnings = [
        r for r in caplog.records
        if "GDPR delete: CV removal failed for" in r.getMessage()
    ]
    assert removal_warnings, "the CV-removal-failure warning did not fire"
    assert any(
        surviving_key in r.getMessage() for r in removal_warnings
    ), "the warning no longer names the surviving storage key"

    alarms = [
        r for r in caplog.records
        if r.levelno == logging.CRITICAL
        and "GDPR erasure INCOMPLETE" in r.getMessage()
    ]
    assert alarms, "the operator alarm did not fire"
    assert surviving_key in (alarms[0].exc_text or ""), (
        "the alarm's traceback must carry the RuntimeError naming the "
        "surviving storage keys — that is where the operator finds them"
    )

    # Sanity: the sweep actually observed the upload pipeline (the
    # profile-save record exists, now without the file name).
    assert any(
        "Saved profile" in r.getMessage() for r in caplog.records
    ), "the 'Saved profile' record is gone — drop the file name, not the record"
