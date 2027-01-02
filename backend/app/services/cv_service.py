"""
CV service — orchestrates CV upload: extract text, store file, run AI profile extraction.

INVARIANT — THE ORIGINAL CV IS IMMUTABLE:
The uploaded PDF and its extracted text (Profile.cv_text / cv_file_path) are the
permanent reference point for the whole system. They are written exactly once,
at upload time, and are never modified by any later pipeline stage. Every job
specific version lives in its own ApplicationDraft row (see draft_service).

Re-uploading replaces THIS user's profile row in place and stores a NEW file;
the object it replaces is deleted at re-upload (P1-5a) unless a still-open
draft snapshotted it (its package needs its original CV until sent — GDPR
erasure sweeps snapshot paths when the account dies). The previous claim that
"a new profile row is created and old files are deactivated" was false: the
row was overwritten and the old file orphaned on disk, surviving erasure.
"""

import hashlib
import logging
import os
import uuid
from typing import Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Profile
from app.schemas.common import dump_json_list, parse_json_list
from app.services.ai_service import ai_service_available, get_ai_service
from app.services.file_service import FileService

logger = logging.getLogger(__name__)

UPLOAD_DIR = os.getenv("CV_UPLOAD_DIR", "uploads/cvs")


def _store_cv_file(content: bytes, filename: str) -> Tuple[str, str]:
    """Persist the CV PDF via the storage backend (local disk by default,
    Supabase Storage when STORAGE_BACKEND=supabase) so it can be attached
    to applications. Returns (storage key, original safe filename).

    The stored object's name is uuid4().hex + the extension — NEVER any
    part of the uploaded file name: a CV name is typically the person's
    own name (Firstname_Lastname_CV.pdf), and the key is what storage
    INFO lines, erasure warnings and the operator alarm log. The safe
    name still travels as the SECOND value (Profile.cv_file_name, the
    attachment's display name) — only the key is anonymised."""
    from app.services.storage import get_storage

    safe = filename.rsplit("/", 1)[-1].replace(" ", "_") or "cv.pdf"
    ext = ".docx" if safe.lower().endswith(".docx") else ".pdf"
    stored_name = f"{uuid.uuid4().hex}{ext}"
    mime = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext == ".docx"
        else "application/pdf"
    )
    key = get_storage().save(stored_name, content, mime)
    return key, safe


#: WO-23 Part B bounds: 30 items x 200 characters. Enforced STRICTLY at
#: the profile editor (400 back to the user) and LENIENTLY at attest
#: (the attestation always lands; the profile save is skipped when the
#: bound would break — the draft must never stay blocked over a bound).
VOUCHED_FACTS_MAX_ITEMS = 30
VOUCHED_FACTS_MAX_CHARS = 200


def normalize_vouched_facts(items) -> list:
    """Strip and drop empties; raise ValueError past the 30x200 bound."""
    out = []
    for it in items or []:
        s = str(it).strip()
        if s:
            out.append(s)
    if len(out) > VOUCHED_FACTS_MAX_ITEMS:
        raise ValueError(
            f"At most {VOUCHED_FACTS_MAX_ITEMS} vouched facts — "
            f"got {len(out)}"
        )
    for s in out:
        if len(s) > VOUCHED_FACTS_MAX_CHARS:
            raise ValueError(
                f"Each vouched fact is at most {VOUCHED_FACTS_MAX_CHARS} "
                f"characters — '{s[:40]}…' is {len(s)}"
            )
    return out


#: WO-23: the single rendering of user-confirmed facts (profile vouched
#: facts, per-draft attestations). The header sentence is load-bearing
#: guard language — the judge sees this block inside its SOURCE OF TRUTH,
#: and "each line supports only what it states" is what stops a blanket
#: entry ("everything I say is true") from blessing an unrelated claim
#: the AI invented. Layer A needs no instruction (substring-on-atoms),
#: but the generator also reads this block, where the sentence is
#: on-message anyway: use the fact, don't extrapolate from it.
CONFIRMED_FACTS_HEADER = (
    "Facts the user has personally confirmed (each line supports only "
    "what it states):"
)


def confirmed_facts_block(lines) -> str:
    """Render confirmed facts as a delimited list; '' when there are none.

    One implementation shared by build_profile_context (vouched facts)
    and the draft guard source (this draft's attestations) — duplicated
    presentations are how one side drifts and the other doesn't.

    Each fact is one quoted line (WO-19 A): a confirmed claim began as
    tailored text, so it can carry posting text, and a line break in it
    would forge a heading in the source of truth. Inner double quotes become
    single ones rather than being escaped: the tailor copies facts into
    documents an employer reads, and a backslash must not go along. The
    matcher never sees this block.

    Args:
        lines: The confirmed facts, or None.

    Returns:
        The block with a leading newline, or ''.
    """
    items = [" ".join(str(line).split()) for line in (lines or [])]
    # A backslash at the end would read as escaping the closing quote.
    items = [item.replace('"', "'").rstrip("\\ ") for item in items]
    items = [f'"{item}"' for item in items if item]
    if not items:
        return ""
    return "\n" + CONFIRMED_FACTS_HEADER + "\n" + "\n".join(
        f"- {item}" for item in items
    )


def build_profile_context(
    profile: Profile, include_derived: bool = True,
    include_vouched: bool = True,
    include_work_rights: bool = True,
) -> str:
    """Compact text summary of the profile + preferences fed to the matcher."""
    skills = parse_json_list(profile.skills)
    preferred = parse_json_list(profile.preferred_roles)
    excluded = parse_json_list(profile.exclude_keywords)
    roles = parse_json_list(profile.recent_roles)

    skill_names = [s.get("name", "") if isinstance(s, dict) else str(s) for s in skills]
    role_lines = [
        f"- {r.get('title','')} at {r.get('company','')} ({r.get('period','')})"
        if isinstance(r, dict) else str(r)
        for r in roles
    ]

    # include_derived=False renders ONLY user-entered fields: the
    # fabrication guard verifies against this (WO-01 review r5). Derived
    # fields (title, skills) are extraction-model OUTPUT — 'REST API
    # Design' absent from the CV was silently blessed when the whole
    # context was guard truth. The model still sees them (its prompt
    # uses the default); the guard must not trust them.
    lines = []
    if include_derived and profile.professional_title:
        lines.append(f"Professional title: {profile.professional_title}")
    # NOTE: experience_years is DELIBERATELY not rendered. The CV says
    # '20 years in regulated operations'; a bare 'Years of experience: 20'
    # next to an aspirational junior title strips the domain qualifier and
    # hands the model '20 years of development' — the root cause of the
    # judge's competence-inflation findings (WO-01 review, 2026-08-28).
    # The full CV text is included in every prompt and states it truthfully.
    if include_derived and skill_names:
        lines.append(f"Skills: {', '.join(skill_names[:40])}")
    if profile.location:
        lines.append(f"Location: {profile.location}")
    lines.append(f"Open to remote: {'yes' if profile.remote_ok else 'no'}")
    languages = parse_json_list(profile.languages)
    if languages:
        lines.append(
            f"Working languages (jobs in other languages are a poor fit): {', '.join(languages)}"
        )
    if preferred:
        lines.append(f"Preferred roles: {', '.join(preferred)}")
    if profile.preferred_locations:
        lines.append(f"Preferred locations: {profile.preferred_locations}")
    if profile.min_salary:
        lines.append(f"Minimum salary: {profile.min_salary}")
    if excluded:
        lines.append(f"Hard excludes (skip jobs containing): {', '.join(excluded)}")

    context = "\n".join(lines)
    if role_lines:
        context += "\nRecent roles:\n" + "\n".join(role_lines)
    # WO-23: vouched facts render OUTSIDE the include_derived gate —
    # user-entered, like location and languages. The generator's prompt
    # (default call) and the guard's source (include_derived=False) both
    # see them; feeding one and not the other is the guard-untraceable
    # trap (guard-only -> the AI never uses them; prompt-only -> the AI
    # uses them and the guard blocks it).
    # Review fix R4 (2026-09-15): include_vouched=False excludes them —
    # the MATCHER opts out. Matching scores must stay comparable under
    # one MATCHING_INPUT_COMPOSITION_VERSION; a vouched fact confirmed
    # for one job must not shift scores for unrelated jobs.
    if include_vouched:
        context += confirmed_facts_block(parse_json_list(
            getattr(profile, "vouched_facts", None)))
    # WO-19 part B: the tailor is licensed to state the user's real work
    # rights (closing the WO-01 "EU citizen" invention vector) — and the
    # guard MUST see the same line (guard source >= generator input) or
    # the truthful statement gets flagged. User-entered, so it renders
    # OUTSIDE the include_derived gate; matching opts out (input
    # composition frozen for score comparability). TAILOR composition v3.
    if include_work_rights:
        # Round-1 finding 2: the line is SCOPED to the answered country
        # with an explicit never-elsewhere instruction — one profile-wide
        # answer must never license (nor let the guard sanction) a claim
        # for another jurisdiction. post-Brexit GB is outside the EEA.
        from app.services.eligibility_lexicon import work_rights_line

        context += "\n" + work_rights_line(
            getattr(profile, "work_rights", None),
            getattr(profile, "country", None),
        )
    return context


_UPLOAD_CLAIM_TRIES = 5  # re-claims when another upload moved the profile first


def _open_draft_uses(db: Session, user_id, cv_file_path) -> bool:
    """An open draft that snapshotted this CV: its package needs the file."""
    from app.models import ApplicationDraft

    return db.query(ApplicationDraft.id).filter(
        ApplicationDraft.user_id == user_id, ApplicationDraft.cv_file_path == cv_file_path,
        ApplicationDraft.status != "submitted",
    ).first() is not None


def _claim_profile_for(db: Session, user_id, path: str):
    """Point the person's profile row at a newly stored CV; returns (the
    profile, the key the row held before, or None).

    Two uploads of one person can overlap (two tabs), so the row moves by
    compare-and-set on the key it held when it was read; an upload that
    lost re-reads and replaces what the winner put there, instead of
    leaving the winner's file stored with nothing knowing it. The caller
    fills in the rest of the row and commits, so file, text, name and
    size always come from one upload. Before the row moves off a key no
    open draft still uses, the key is remembered until its file is gone.
    A first upload inserts the row; one that lost that insert to another
    first upload claims the winner's row."""
    from app.core.database import release_transaction

    for _ in range(_UPLOAD_CLAIM_TRIES):
        profile = db.query(Profile).filter(Profile.user_id == user_id).first()
        if profile is None:
            db.add(Profile(user_id=user_id, is_active=1, cv_file_path=path))
            try:
                db.flush()
            except IntegrityError:  # another first upload got there first
                db.rollback()
                continue
            return db.query(Profile).filter(Profile.user_id == user_id).one(), None
        replaced = profile.cv_file_path
        kept = replaced is None or _open_draft_uses(db, user_id, replaced)
        if not kept:
            release_transaction(db)
            _remember_failed_cv_deletion(
                user_id, replaced, None, why="the profile is moving off it",
                at_stake="its deletion is tried next; if that fails too, the file "
                         "is an orphan the operator must purge",
            )
        held = (
            Profile.cv_file_path.is_(None) if replaced is None
            else Profile.cv_file_path == replaced
        )
        moved = (
            db.query(Profile)
            .filter(Profile.user_id == user_id, held)
            .update({"cv_file_path": path}, synchronize_session=False)
        )
        if moved:
            return profile, replaced
        db.rollback()
        if not kept:
            # Another upload moved the profile first and owns this key now.
            # Retire it all the same: the key this upload wrote down must not
            # outlive a file that upload has already deleted.
            _retire_replaced_cv(db, user_id, replaced)
    raise RuntimeError(
        f"Upload of {path} (user={user_id}): the profile kept moving under it"
    )


def create_or_replace_profile_from_cv(
    db: Session,
    file_content: bytes,
    filename: str,
    *,
    user_id,
    extract: bool = True,
) -> Profile:
    """
    Upload flow: validate + extract text (PDF or Word .docx), store the
    file, run AI profile extraction, and save as THE USER'S profile
    (one each — re-upload replaces that user's own profile, never
    anyone else's). Legacy binary .doc is deliberately NOT accepted:
    no pure-Python parser exists; the error tells the user to re-save.

    extract=False (WO-31, the upload route): store the CV and text only —
    the AI extraction runs as a queued ai_job (run_extract_job), so
    provider load delays the profile fields instead of silently losing
    them. Existing derived fields survive until it lands.
    """
    if (filename or "").lower().endswith(".docx"):
        FileService.validate_size(file_content)
        if not FileService.is_docx(file_content):
            raise ValueError("File is not a valid Word document (.docx)")
        cv_text = FileService.extract_text_from_docx(file_content)
    else:
        FileService.validate_pdf(file_content)
        cv_text = FileService.extract_text_from_pdf(file_content)
    # Second value (the safe name) is deliberately dropped here: it is
    # Profile.cv_file_name's business (set below from the RAW name), and
    # logging it would reintroduce the name this change removes.
    path, _safe_name = _store_cv_file(file_content, filename)
    # The file is stored from here on: whatever fails before the profile
    # points at it, its key is written down first.
    try:
        profile, replaced_path = _save_uploaded_cv(
            db, path, cv_text, filename, file_content, user_id=user_id, extract=extract
        )
    except Exception:
        try:
            db.rollback()
        finally:
            # Even when the rollback itself fails (a connection that died):
            # the row is written on another connection.
            _remember_failed_cv_deletion(
                user_id, path, None, why="the upload failed before the profile pointed "
                "at it", at_stake="the file is an orphan the operator must purge",
            )
        raise
    db.refresh(profile)

    # P1-5a: the NEW object is safely committed — retire the one it
    # replaced. This runs AFTER the commit so a failed delete can never
    # roll back the upload itself.
    if replaced_path and replaced_path != path:
        _retire_replaced_cv(db, user_id, replaced_path)
    # Beta onboarding (2026-09-03): the CV parse is the first moment we
    # know the user's name — sync it onto the Resend contact so drip
    # emails 2-6 greet personally (the contact starts as "there").
    # Post-commit and best-effort by contract: a Resend hiccup must
    # never fail the upload.
    if extract:
        # Deferred uploads sync when run_extract_job lands the name.
        _sync_contact_first_name(db, profile, user_id=user_id)

    # No file name here (cv-key-no-filename): it is typically the person's
    # own name, and this record outlives the CV. The profile id and user
    # id stay — they are what an operator joins on.
    logger.info("Saved profile id=%s (user=%s)", profile.id, user_id)
    return profile


def _save_uploaded_cv(db: Session, path: str, cv_text: str, filename: str,
                      file_content: bytes, *, user_id,
                      extract: bool = True) -> Tuple[Profile, Optional[str]]:
    """The upload from the stored file to the profile's commit. Returns
    the profile and the key the row held before, or None; from the commit
    on, the profile knows the new file."""
    extracted: Optional[dict] = None
    if not extract:
        pass
    elif ai_service_available():
        try:
            extracted = get_ai_service().extract_profile(cv_text)
        except Exception as e:  # noqa: BLE001 — never fail the upload over AI hiccups
            logger.warning("AI profile extraction failed (continuing with raw CV): %s", e)
    else:
        logger.warning("GLM_API_KEY not set — profile stored with CV text only; AI matching disabled")

    # Per-user: replace THIS user's profile if it exists (the singleton
    # takeover — second upload stealing the whole app — died with this)
    profile, replaced_path = _claim_profile_for(db, user_id, path)
    profile.cv_text = cv_text
    profile.cv_file_path = path
    profile.cv_file_name = filename.rsplit("/", 1)[-1]
    profile.cv_file_size = len(file_content)
    if extracted and _extraction_complete(extracted):
        _apply_extraction(profile, extracted)
    elif not extract:
        pass  # queued: run_extract_job applies the fields when it lands
    else:
        # AI-11 (live-confirmed): a malformed extraction parses to {} (and
        # a raised one lands here too — the except above leaves it None).
        # _apply_extraction(profile, {}) NULLs full_name/email/phone/title/
        # years, so a re-upload during a Z.ai hiccup wiped a previously-good
        # profile. The write is guarded HERE because raising inside the AI
        # service does not help — this function swallows it. An empty
        # extraction is a no-op for the derived fields: the new CV text and
        # file metadata above still land, and the existing fields survive.
        # 2026-10-30 audit: a reply that parses but omits keys is the same
        # format failure — the prompt demands every key ("string or empty"),
        # so a missing key is model slop, not a sparse CV. Replace-semantics
        # on a partial dict nulls every omitted field (the AI-11 wipe one
        # level shallower).
        logger.warning(
            "AI profile extraction produced no complete field set for user "
            "%s — keeping existing profile fields (keys=%r)",
            user_id, sorted(extracted.keys()) if extracted else None,
        )
    db.add(profile)
    db.commit()
    return profile, replaced_path


def _sync_contact_first_name(db: Session, profile: Profile, *, user_id) -> None:
    """Best-effort Resend contact name sync (never fails the caller)."""
    if not profile.full_name:
        return
    from app.models import User
    from app.services.onboarding_service import update_contact_first_name

    account = db.query(User).filter(User.id == user_id).first()
    if account and account.email:
        update_contact_first_name(
            str(account.email), profile.full_name.split()[0]
        )


def cv_sha256(cv_text: Optional[str]) -> str:
    return hashlib.sha256((cv_text or "").encode("utf-8")).hexdigest()


def _retire_replaced_cv(db: Session, user_id, replaced_path: str) -> None:
    """Delete the CV storage object a re-upload replaced (P1-5a).

    The replaced object is otherwise referenced by NOTHING while erasure
    only deletes the profile's CURRENT path — the live-confirmed orphan
    that outlived GDPR deletion. Kept alive ONLY when a still-open draft
    snapshotted it: that draft's package must be able to attach the CV it
    was tailored from (erasure sweeps snapshot paths when the account
    dies; the draft check runs again here, after the profile moved, so a
    draft prepared in between keeps its file). Best-effort by design — a
    storage hiccup logs a warning and never fails the upload (the new
    object is already stored) — but the failed key is REMEMBERED
    (pending_file_deletions), so the person's account deletion still
    finds and deletes that file instead of leaving it stored for good
    with nothing pointing at it.

    The key is remembered before the profile moves off it
    (_claim_profile_for) and dropped once the file is gone. A remembered
    key may still be in use by another draft, so only the file's own
    deletion drops a row, and a clean-up job must check profiles and
    drafts first.
    """
    from app.core.database import release_transaction
    from app.services.file_deletions import forget_pending_deletion
    from app.services.storage import get_storage

    if _open_draft_uses(db, user_id, replaced_path):
        logger.info(
            "Keeping replaced CV object %s — still snapshotted by an open "
            "draft (erasure will sweep it when the account is deleted)",
            replaced_path,
        )
        return
    # No pooled connection through the storage call: one that fails opens a
    # second session on the same pool (5 + 10) to remember the key.
    release_transaction(db)
    try:
        if get_storage().delete(replaced_path):
            logger.info("Deleted replaced CV object %s (user=%s)", replaced_path, user_id)
    except Exception as e:  # noqa: BLE001 — never fail the upload over cleanup
        logger.warning(
            "Could not delete replaced CV object %s (user=%s) — the new CV "
            "is stored; orphan cleanup did not complete: %s",
            replaced_path, user_id, e,
        )
        _remember_failed_cv_deletion(
            user_id, replaced_path, e, why="its deletion failed; erasure must come "
            "back for it", at_stake="the file is an orphan the operator must purge",
        )
    else:
        # Gone, or never there: nothing is pending for it any more.
        try:
            forget_pending_deletion(user_id, replaced_path)
        except Exception as e:  # noqa: BLE001 — a stale row, not a lost file
            logger.warning("Could not drop the pending deletion of CV object %s "
                           "(user=%s): %s — a stale row, no file to purge",
                           replaced_path, user_id, e)
    finally:
        # ...and back on this worker thread: the route reads the session on
        # the event loop, where a checkout waits with the whole API behind it.
        db.connection()


def _remember_failed_cv_deletion(user_id, storage_path: str, cause, *, why, at_stake) -> None:
    """Remember a storage key so the person's erasure comes back for its
    file (app/services/file_deletions.py): after a failed deletion, before
    the profile moves off it, or after a failed upload. Best-effort: a
    database hiccup here must not fail an upload — it is logged, and
    `at_stake` says what is then at risk."""
    from app.services.file_deletions import remember_pending_deletion

    try:
        if remember_pending_deletion(user_id, storage_path):
            logger.info("Remembered CV object %s (user=%s): %s", storage_path, user_id, why)
    except Exception as remember_error:  # never fail the upload
        logger.warning(
            "Could not remember CV object %s (user=%s): %s, and the key was "
            "not stored (%s) — %s", storage_path, user_id, why, remember_error, at_stake,
        )


#: Every key _apply_extraction writes. The extract prompt demands ALL of
#: them ("string or empty" for the scalars), so a reply missing any key is
#: a format failure, not a sparse CV — degenerate, same class as {}.
#: If _apply_extraction learns a new field, this tuple must learn it too.
_EXTRACTION_KEYS = (
    "full_name", "email", "phone", "location", "professional_title",
    "experience_years", "skills", "recent_roles", "education",
    "certifications", "keywords", "summary",
)


def _extraction_complete(extracted: dict) -> bool:
    """True when the reply carries every key (presence, not truthiness —
    empty strings are legitimate values for a sparse CV)."""
    return all(k in extracted for k in _EXTRACTION_KEYS)


def _apply_extraction(profile: Profile, extracted: dict) -> None:
    """Write AI-extracted fields onto the profile."""
    profile.full_name = extracted.get("full_name") or None
    profile.email = extracted.get("email") or None
    profile.phone = extracted.get("phone") or None
    profile.location = extracted.get("location") or None
    profile.professional_title = extracted.get("professional_title") or None
    profile.experience_years = _safe_int(extracted.get("experience_years"))
    profile.skills = dump_json_list(extracted.get("skills") or [])
    profile.recent_roles = dump_json_list(extracted.get("recent_roles") or [])
    profile.education = dump_json_list(extracted.get("education") or [])
    profile.certifications = dump_json_list(extracted.get("certifications") or [])
    profile.keywords = dump_json_list(extracted.get("keywords") or [])
    profile.ai_summary = extracted.get("summary") or None


def get_active_profile(db: Session, *, user_id) -> Optional[Profile]:
    """The caller's profile — never anyone else's.

    user_id is REQUIRED and keyword-only. There is deliberately no
    unscoped fallback: every previous version of this function resolved a
    bare call to *some* profile (newest, then oldest), and that convenience
    is exactly what produced the three cross-tenant P0 leaks — the tailoring
    input, the outbound sender identity, and the attached original CV all
    silently belonged to another account.

    A forgotten user_id is now a TypeError at the call site instead of a
    stranger's CV in an employer's inbox. The scheduler already resolves a
    per-user id before every run (scheduler.py), so no system-context path
    needs an unscoped lookup.
    """
    return db.query(Profile).filter(Profile.user_id == user_id).first()


def _safe_int(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
