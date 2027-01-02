"""
Draft service — the application-preparation stage between match approval
and submission.

Flow: user approves a match -> create_draft_for_job() runs AI tailoring ->
user reviews/edits the package in the UI -> submit_draft() sends it
(email with tailored PDFs, or browser/manual queue).

INVARIANT — THE ORIGINAL CV IS NEVER TOUCHED:
profile.cv_text and the stored PDF are read-only inputs here. Tailoring
always writes to THIS draft's cover_letter / tailored_cv columns, one row
per job. The original CV stays the permanent reference for every future
match and every future draft, and is attached unmodified alongside the
tailored documents when sending — the DRAFT'S SNAPSHOT of the CV path
(P1-5b), not the profile's current path, so a re-upload mid-review can
never pair old-tailored documents with a brand-new CV.
"""

import hashlib
import json
import logging
from typing import List, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.timeutil import utc_now
from app.models import Application, ApplicationDraft, JobPosting, MatchResult, Profile
from app.services import pdf_service
from app.services.ai_service import ai_service_available, get_ai_service
from app.services.cv_service import build_profile_context
from app.services.fabrication import claim_text
from app.services.matcher_service import _job_text

logger = logging.getLogger(__name__)

# WO-01 Layer C: after this many regeneration attempts a surviving
# high-confidence finding is the model REPEATEDLY asserting something
# the CV does not support — block, don't retry again.
MAX_FABRICATION_RETRIES = 2

# Function words only — enough to tie a claim to the CV LINE it conflicts
# with without pretending to do semantics. Swedish + English articles,
# pronouns, conjunctions, prepositions. WO-23: the 2026-09-10 Experis
# block quoted lines that matched ONLY the preposition "under" — the
# Swedish function words that were missing are here now.
_CLAIM_STOPWORDS = frozenset(
    "the a an and or in of to for with my me i am is are both have has "
    "was were this that och eller i på med för att som jag är av en ett "
    "till från inte även under över inom utom genom utan mot hos när då "
    "både alla sin sina deras vår era detta dessa sedan redan".split()
)


def _cv_lines_near_claims(cv_text: str, high, max_lines: int = 2) -> list:
    """CV lines sharing informative tokens with an unsupported claim,
    RANKED by overlap (WO-23 fix).

    The live case this exists for (2026-09-02, owner account): the letter
    claimed "Jag är obehindrad i både svenska och engelska" while the CV
    line says "Svenska (god nivå, daglig användning)" — the block message
    naming only the claim read as "the guard didn't see my languages".
    Quoting the conflicting line puts the answer on screen. Pure token
    overlap, casefolded, unicode-word tokens; bounded, no semantics.

    2026-09-10 (fixed in WO-23): taking the first two matches top-down let
    a one-token line ("Under studietiden…") crowd out the line that
    actually carried the conflict — matches now rank by shared-token
    count, ties broken by CV order (stable sort).
    """
    import re

    def toks(s: str) -> set:
        return {t for t in re.findall(r"[^\W_]+", s.lower()) if len(t) >= 4}

    claim_tokens: set = set()
    for c in high:
        claim_tokens |= toks(str(getattr(c, "value", ""))) - _CLAIM_STOPWORDS
    if not claim_tokens:
        return []
    scored: list = []
    for order, line in enumerate(cv_text.splitlines()):
        line = line.strip()
        if len(line) < 8:
            continue
        overlap = len(toks(line) & claim_tokens)
        if overlap:
            trimmed = line if len(line) <= 140 else line[:137] + "..."
            scored.append((-overlap, order, trimmed))
    scored.sort()
    out: list = []
    for _, _, trimmed in scored[:max_lines]:
        if trimmed not in out:
            out.append(trimmed)
    return out


def fabrication_block_error(cv_text: str, high) -> str:
    """The Layer C block message. Names the unsupported claims and, when
    the CV has lines near them, quotes those lines — the fix is on screen
    instead of a support question."""
    named = ", ".join(sorted({claim_text(c) for c in high}))
    msg = (
        "Blocked by the fabrication guard: the tailored document "
        f"repeatedly asserts claims your CV does not support ({named})."
    )
    near = _cv_lines_near_claims(cv_text, high)
    if near:
        quoted = "; ".join(f'"{line}"' for line in near)
        msg += f" Your CV says: {quoted}."
    return msg + " Fix or confirm them below, or regenerate."


def get_ai_service_with_judge():
    """The AI service when the production judge is enabled; None when
    FABRICATION_JUDGE=off (emergency cost lever — Layer A still guards)."""
    if getattr(settings, "FABRICATION_JUDGE", "on") == "off":
        return None
    return get_ai_service()


def _attested_entries(draft: ApplicationDraft) -> list:
    """Attestation records on THIS draft: {claim, context, at,
    saved_to_profile}. They scope the guard (a confirmed use must not
    re-flag — that is the loop the 2026-09-10 Experis block had no exit
    from) WITHOUT clearing the value's other uses (round 5)."""
    from app.schemas.common import parse_json_list

    entries = parse_json_list(getattr(draft, "fabrication_attested", None))
    return [e for e in entries if isinstance(e, dict) and e.get("claim")]


def _finding_view(f) -> tuple:
    """(kind, value, context) from a Claim object OR a findings-JSON
    dict — check_package works on Claims, the recovery paths on parsed
    JSON, and _resolves_finding serves both."""
    if isinstance(f, dict):
        return (str(f.get("kind", "")), str(f.get("value", "")),
                str(f.get("context") or ""))
    return (str(getattr(f, "kind", "")), str(getattr(f, "value", "")),
            str(getattr(f, "context") or ""))


def check_package(profile: Profile, job: JobPosting,
                  cover_letter: str, tailored_cv: str,
                  attested=()) -> tuple:
    """WO-23 constraint 5: ONE implementation of 'check a package'.

    Layer A + the production judge over the GIVEN text. Generation and
    re-check call this same function — duplicated thresholds are what
    dismissed 62 matcher rows on a single sample.

    Round 5 (per-use confirmations): Layer A runs against the plain
    source (CV + user-entered context — NO attested text), so a
    repeated value flags EACH use with its own sentence; the uses the
    user confirmed are then exempted by (value, context) — never the
    value alone, which cleared uses the user never saw. The judge's
    source ADDS the confirmed sentences (with the each-line-supports-
    only-what-it-states header) so it does not re-flag what the user
    confirmed; its source is never smaller than the generator's input
    (2026-08-31 invariant — the Layer-A exemption is explicit and
    per-use, functionally stronger than source text).

    Returns (high, advisory) claim lists; never mutates the draft row —
    the caller decides what a finding means (generation regenerates and
    blocks; re-check reports and resolves). Judge transport failures
    raise (fail-closed; the caller's except handles them).
    """
    from app.services.ai_service import CV_GUARD_CHARS
    from app.services.cv_service import confirmed_facts_block
    from app.services.fabrication import split_tiers, unsupported_claims

    document = f"{cover_letter or ''}\n{tailored_cv or ''}"
    layer_a_source = (
        f"{profile.cv_text[:CV_GUARD_CHARS]}\n"
        f"{build_profile_context(profile, include_derived=False)}"
    )
    findings = unsupported_claims(
        layer_a_source,
        document,
        allowed_names=[n for n in (job.company, job.title) if n],
    )
    high, advisory = split_tiers(findings)

    # Per-use exemption: only the (value, sentence) uses the user
    # confirmed leave the high list. The value's other uses stay.
    high = [c for c in high
            if not any(_resolves_finding(a, c) for a in attested)]

    # WO-02: the production judge — semantic evidence Layer A cannot
    # see. Runs after Layer A is clean; a finding joins the
    # high-confidence path. Kill switch: FABRICATION_JUDGE=off.
    if not high and get_ai_service_with_judge():
        # The confirmed block carries the CLAIM VALUES only — never the
        # finding's sentence, which would tell the judge its unconfirmed
        # claims ("team of 12" beside a confirmed "40%") are user-true
        # (round-3 finding, resurfaced in round 5). Per-use scoping is
        # the Layer A exemption above; the judge only needs to know not
        # to re-flag the confirmed value.
        judge_source = layer_a_source + confirmed_facts_block(
            [str(a.get("claim", "")).strip() for a in attested])
        judge_claims = get_ai_service_with_judge().judge_fabrication(
            judge_source, document)
        if judge_claims:
            judge_high = [
                type("JudgeClaim", (), {
                    "value": c.get("claim", "?"),
                    "kind": "judge", "tier": "high",
                    "context": c.get("why", ""),
                })() for c in judge_claims
            ]
            # A judge claim the user already confirmed does not re-block
            # (judge claims are unique-valued; no per-use ambiguity).
            high = [c for c in judge_high
                    if not any(_resolves_finding(a, c) for a in attested)]
    return high, advisory




DRAFT_DIR = "uploads/drafts"


class DraftError(Exception):
    """Raised when a draft cannot be created or submitted."""


class DraftConflictError(DraftError):
    """Another dispatch owns the draft's submission ('sending' claim held,
    or an application already exists). The caller's package is FINE — the
    route maps this to 409, not 400."""


class EmailApplyDisabledError(DraftError):
    """Email apply is switched off (beta, 2026-09-01: it returns sending
    from the user's own Gmail). Not a conflict and not a bad package —
    the DraftError handler maps this to 400 with the beta message."""


class OriginalCvUnreadableError(Exception):
    """The stored original CV could not be read at dispatch time (the
    2026-10-30 D1 audit branch): nothing was sent, nothing was lost.

    J-2: raised by BOTH send paths (draft_service._send_with_pdfs and
    apply_service._send_email_application) so the one handler each of
    them has can give this failure its own user-facing advice (re-upload
    first, then retry). The exception's own text is server-side only.
    """


# J-2: the user-facing send-failure messages — fixed strings, because
# the SDK's exception text (the only thing that varied before) is
# server-side knowledge, never copy for the application's error column.
# Both messages say the one fact that matters first: nothing was sent.
SEND_FAILED_MESSAGE = (
    "Something went wrong while sending, so the email was not sent. "
    "You can retry it from this application."
)
CV_UNREADABLE_MESSAGE = (
    "We could not read your original CV file, so the email was not sent. "
    "Please re-upload your CV, then retry it from this application."
)

# J-6: the message for a send whose OUTCOME IS UNKNOWN. A dispatch that
# died of a timeout or a dropped connection may already have delivered:
# telling the user "the email was not sent" invites a blind retry and a
# second employer email. This message claims exactly what is known and
# names the guarantee that makes retrying safe — the send carries an
# idempotency key (_idempotency_key), so Resend dedupes an unchanged
# resend and never delivers it twice.
SEND_OUTCOME_UNKNOWN_MESSAGE = (
    "We could not confirm whether the email was sent. You can retry it "
    "from this application; an unchanged email is never delivered twice."
)

# J-4: the user-facing messages for a failed tailoring and a failed
# re-check — fixed strings, ONE definition each, taken by EVERY arm
# (inline here and in the ai_jobs drainer's fail handlers). The
# exception's own text and type never reach them: they are logged with
# the traceback server-side. Both say the one action that is right,
# because the failure is the AI provider's, not the user's — and the
# re-check one says first what the user most needs to know: their edited
# text is still on the draft.
TAILORING_FAILED_MESSAGE = "Tailoring failed. Press Try again."
RECHECK_FAILED_MESSAGE = (
    "Re-check failed. Your text is saved. Press Check again."
)

# The SDK wraps every failure of its own HTTP transport (timeout, dropped
# connection) in a ResendError of this error_type. That is NOT an answer
# from Resend: the request may already have reached it and been accepted.
RESEND_TRANSPORT_ERROR_TYPE = "HttpClientError"

# J-8: Resend's idempotency conflict. A 409 answer means a request under
# THIS key was already processed — the email may well be delivered — so
# it is the opposite of 'not sent'.
RESEND_IDEMPOTENCY_CONFLICT = 409

# The SDK's rejection type, resolved once here. It is a pinned
# dependency; the except keeps an SDK-less import (a script importing
# this module for its pure helpers) working rather than crashing.
try:
    from resend.exceptions import ResendError as _ResendRejection
except ImportError:  # pragma: no cover — the SDK ships with the backend
    _ResendRejection = ()


def _resend_rejected(exc: BaseException) -> bool:
    """J-6/J-8: is it PROVEN that nothing was sent?

    True for a resend.exceptions.ResendError that Resend ANSWERED with
    an HTTP 4xx code other than 409 (validation, quota, bad key): Resend
    saw the request and refused it, so nothing was accepted and J-2's
    "the email was not sent" wording is the truth. Also true for
    KeylessSendUnavailableError — that refusal fires BEFORE dispatch, so
    nothing has left the machine either. Everything else a dispatch can
    raise leaves the delivery outcome UNKNOWN — the SDK's transport
    wrapper (a ResendError whose error_type is
    RESEND_TRANSPORT_ERROR_TYPE: no HTTP answer, the request may already
    be in), a 409 (Resend's idempotency conflict: this key's request was
    already processed, so the email may be delivered), any 5xx answer
    (Resend saw the request and failed on its own side — acceptance is
    not disproved), and any exception raised outside the SDK.
    """
    if isinstance(exc, KeylessSendUnavailableError):
        return True  # J-8: refused before anything was dispatched
    if not isinstance(exc, _ResendRejection):
        return False
    if getattr(exc, "error_type", None) == RESEND_TRANSPORT_ERROR_TYPE:
        return False
    try:
        status = int(getattr(exc, "code", 0) or 0)
    except (TypeError, ValueError):  # pragma: no cover — code is str or int
        return False
    return 400 <= status < 500 and status != RESEND_IDEMPOTENCY_CONFLICT


def _dispatch_error_message(exc: BaseException) -> str:
    """J-6: the user-facing message for a failed dispatch — only what is
    KNOWN about delivery. Both messages keep the exception's own text
    and type server-side (the caller logs them with the traceback)."""
    if _resend_rejected(exc):
        return SEND_FAILED_MESSAGE
    return SEND_OUTCOME_UNKNOWN_MESSAGE


def email_params_digest(params: dict) -> str:
    """J-8: a one-way digest of EVERY field of an email params dict.

    The values are hashed in a CANONICAL order — keys sorted, the
    attachments sorted by (filename, content) — so the digest answers
    "is this the same email?" and nothing else: two dispatches of the
    same payload give the same digest however they were assembled, and a
    difference in ANY dispatched field (from, reply_to, to, subject,
    text, ... and every attachment's filename and bytes) gives a
    different one. The digest is one-way and hex only — no recipient,
    subject or CV text is readable out of it.
    """
    def _stable(value) -> str:
        try:
            return json.dumps(value, sort_keys=True, ensure_ascii=True)
        except TypeError:  # pragma: no cover — params are JSON payloads
            return repr(value)

    digest = hashlib.sha256()
    for field in sorted(params):
        digest.update(f"field:{field}\n".encode("utf-8"))
        if field == "attachments":
            for attachment in sorted(
                params[field] or (),
                key=lambda a: (str(a.get("filename", "")),
                               str(a.get("content", ""))),
            ):
                digest.update(
                    f"file:{attachment.get('filename')}\n".encode("utf-8")
                )
                digest.update(
                    b"bytes:" + str(attachment.get("content")).encode("utf-8") + b"\n"
                )
        else:
            digest.update(b"value:" + _stable(params[field]).encode("utf-8") + b"\n")
    return digest.hexdigest()


def _idempotency_key(application_id, params: dict) -> str:
    """J-6/J-8: the idempotency key for one application's email — the
    application's id plus a digest of EVERY value actually dispatched.

    Covered (J-8): every field of the params dict handed to
    resend.Emails.send — from and reply_to included — plus every
    attachment's filename and bytes, hashed in a canonical order. Those
    are exactly the values that make one email different from another,
    so two sends of an UNCHANGED application carry the same key (Resend
    dedupes them: at most one delivery) while any change to the payload
    produces a new key — a retry after a change is a new send, and
    Resend never sees one key with two different payloads. The digest is
    one-way: no recipient, subject or CV text is readable out of the
    key. The application id prefix keeps two applications with identical
    content on different keys.

    The hash is stable across a re-render because the PDFs are
    reproducible: pdf_service pins fpdf2's creation date, so the same
    draft text renders to the same bytes a second apart.
    """
    return f"{application_id}-{email_params_digest(params)}"


def feedback_notification_key(params: dict) -> str:
    """J-8: the idempotency key for the owner's feedback notification.

    No application row stands behind this email, so the key is a
    one-way digest of the notification's FULL params: the same
    notification retried (a resubmit, a redelivery loop) carries the
    same key and Resend delivers it once, while any difference in its
    payload carries a different one. Nothing personal — message text,
    category, the account's address — is readable out of the digest.
    """
    return f"feedback-{email_params_digest(params)}"


class KeylessSendUnavailableError(Exception):
    """J-8: resend.Emails.send cannot carry an idempotency key — its
    signature has no `options` parameter, so the callable predates the
    Idempotency-Key header.

    Raised BEFORE anything is dispatched. An unkeyed send is a
    duplication hazard (a retried send would not be deduped, which is
    the guarantee J-6's user-facing advice rests on), so the dispatch is
    refused outright. Nothing has left the machine, which is why J-2's
    "the email was not sent" wording is the truth for this failure; the
    caller logs the cause with the traceback.
    """


def _resend_send(resend_module, params: dict, key: str):
    """J-6/J-8: dispatch one email, carrying its idempotency key.

    The key rides the SDK's `options` argument, which the SDK sends as
    the Idempotency-Key header — Resend replays the stored answer for a
    repeated key instead of delivering a second copy, and that is what
    makes "retry it" safe advice for an unknown-outcome send. J-8: the
    key arrives precomputed by the caller, so every dispatch site states
    what its key covers and none can dispatch without one.

    `options` is a later addition to the SDK's send signature, so the
    callable is checked per call — and a callable without it
    REFUSES to dispatch (KeylessSendUnavailableError) rather than send
    unkeyed. The installed SDK takes it — J-6's test drives the real SDK
    with only its HTTP transport faked and asserts the header on the
    wire.
    """
    import inspect

    send = resend_module.Emails.send
    try:
        takes_options = "options" in inspect.signature(send).parameters
    except (TypeError, ValueError):  # pragma: no cover — exotic callables
        takes_options = True
    if not takes_options:
        raise KeylessSendUnavailableError(
            "resend.Emails.send takes no `options` parameter — it cannot "
            "carry an idempotency key, so nothing was dispatched (an "
            "unkeyed send is a duplication hazard: a retry would not be "
            "deduped)"
        )
    return send(params, options={"idempotency_key": key})


def get_draft(db: Session, draft_id: int) -> Optional[ApplicationDraft]:
    return db.query(ApplicationDraft).filter(ApplicationDraft.id == draft_id).first()


def list_drafts(db: Session, limit: int = 100, *, user_id) -> List[ApplicationDraft]:
    return (
        db.query(ApplicationDraft)
        .filter(ApplicationDraft.user_id == user_id)
        .order_by(ApplicationDraft.updated_at.desc())
        .limit(limit)
        .all()
    )


def _snapshot_cv(draft: ApplicationDraft, profile: Profile) -> None:
    """P1-5b: snapshot the CV reference this tailoring runs against. The
    profile's path moves on re-upload; without the snapshot the send
    path cannot know which CV the package was built from, and a
    CV-old-tailored package emails CV-new as its "original CV".
    Refreshed on every (re)generation — the package now being built IS
    against the current CV. The early-return reuse of an untouched
    'ready' draft keeps its original snapshot (package unchanged)."""
    draft.cv_file_path = profile.cv_file_path
    draft.cv_hash = hashlib.sha256(
        (profile.cv_text or "").encode("utf-8")
    ).hexdigest()


def _remember_left_cv(db: Session, draft: ApplicationDraft, profile: Profile) -> None:
    """The draft is about to stop pointing at a kept CV: remember its key
    first, so the account deletion still finds the file (the file itself
    stays). Runs before any write is staged; a failure stops the move."""
    from app.core.database import release_transaction
    from app.services.file_deletions import remember_pending_deletion

    left = draft.cv_file_path
    if left and left != profile.cv_file_path:
        release_transaction(db)
        remember_pending_deletion(draft.user_id, left)


def _open_draft_row(db: Session, job: JobPosting, existing, *, profile: Profile,
                    user_id, status: str) -> ApplicationDraft:
    """Create (or reset, for a regeneration) the draft row and commit it."""
    match: Optional[MatchResult] = (
        db.query(MatchResult)
        .filter(MatchResult.job_id == job.id, MatchResult.user_id == user_id)
        .first()
    )

    # Reuse the existing row when regenerating a failed draft
    draft = existing or ApplicationDraft(
        user_id=user_id, job_id=job.id, match_id=match.id if match else None
    )
    _remember_left_cv(db, draft, profile)
    draft.status = status
    draft.error = None
    # Review fix R6 (2026-09-15): a regeneration REPLACES the text, so
    # the previous text's attestations die with it — they must not
    # suppress flags on documents they never saw. Their durable channel
    # is profile.vouched_facts (saved at attest time by choice). The
    # block itself is NEVER cleared (constraint 4): regeneration is a
    # recovery, and the fabrication-rate data keeps the block.
    draft.fabrication_attested = None
    draft.fabrication_resolved_at = None
    _snapshot_cv(draft, profile)
    db.add(draft)
    db.commit()
    return draft


def _open_draft(db: Session, job: JobPosting, *, user_id) -> Optional[ApplicationDraft]:
    return (
        db.query(ApplicationDraft)
        .filter(
            ApplicationDraft.job_id == job.id,
            ApplicationDraft.user_id == user_id,
            ApplicationDraft.status != "submitted",
        )
        .first()
    )


def create_draft_for_job(
    db: Session,
    job: JobPosting,
    *,
    profile: Profile,
    force: bool = False,
    user_id,
) -> ApplicationDraft:
    """
    Generate (or regenerate) the tailored application package for an
    approved job, INLINE (tests, scripts, local dev). User requests go
    through queue_draft_for_job — WO-31: provider load queues, never
    fails, a user's draft.

    TENANCY LAYER 1: the profile arrives as a required parameter — this
    function never resolves identity itself. The three cross-tenant P0
    leaks all came from services fetching "the" profile internally; the
    route resolves the caller's profile and hands it in.
    """
    existing = _open_draft(db, job, user_id=user_id)
    if existing and existing.status == "ready" and not force:
        return existing  # already prepared — user should review, not regenerate

    if not profile or not profile.cv_text:
        raise DraftError("Upload your CV before preparing applications")

    if not ai_service_available():
        raise DraftError("GLM_API_KEY not configured — cannot tailor applications")

    draft = _open_draft_row(db, job, existing, profile=profile, user_id=user_id,
                            status="drafting")
    try:
        _tailor_into(db, draft, job, profile)
        db.add(draft)
        db.commit()
        db.refresh(draft)
        return draft
    except Exception as e:  # noqa: BLE001 — surface the failure on the draft row
        db.rollback()
        draft.status = "failed"
        # J-4: one fixed message for every tailoring failure — a provider
        # that stayed busy past the bounded retry (AIBusyError), a
        # malformed package, a transport error. Retrying is the right
        # advice for all of them (the failure is the AI provider's), and
        # the exception's own words are the operator's to read, never the
        # user's.
        draft.error = TAILORING_FAILED_MESSAGE
        db.add(draft)
        db.commit()
        db.refresh(draft)
        logger.error("Draft tailoring failed for job %s: %s: %s", job.id,
                     type(e).__name__, e, exc_info=True)
        return draft


def queue_draft_for_job(
    db: Session,
    job: JobPosting,
    *,
    profile: Profile,
    force: bool = False,
    user_id,
) -> ApplicationDraft:
    """WO-31: the user-facing Prepare. Opens the draft row as 'queued'
    and enqueues ONE tailor job for it; the drainer writes the package.

    Idempotent: a draft already queued (or a legacy 'drafting' row from
    an inline call a deploy killed) gets its existing active job — never
    a second job or a second draft. A 'ready' draft is returned untouched
    unless force (regenerate).
    """
    from app.services import ai_queue

    existing = _open_draft(db, job, user_id=user_id)
    if existing is not None:
        if existing.status == "ready" and not force:
            return existing
        if existing.status == "sending":
            raise DraftConflictError("This application is being sent right now")
        if existing.status in ("queued", "drafting"):
            if existing.status == "drafting":
                existing.status = "queued"
                db.add(existing)
                db.commit()
            ai_queue.enqueue(db, user_id=user_id, kind="tailor", subject_id=existing.id)
            return existing

    if not profile or not profile.cv_text:
        raise DraftError("Upload your CV before preparing applications")
    if not ai_service_available():
        raise DraftError("GLM_API_KEY not configured — cannot tailor applications")

    draft = _open_draft_row(db, job, existing, profile=profile, user_id=user_id,
                            status="queued")
    ai_queue.enqueue(db, user_id=user_id, kind="tailor", subject_id=draft.id)
    return draft


def _tailor_into(db: Session, draft: ApplicationDraft, job: JobPosting,
                 profile: Profile) -> None:
    """Tailor + guard, staging the result on the draft (ready, or failed
    with a fabrication block). NEVER commits: the inline path commits it,
    the ai_jobs drainer commits it together with the job's completion so
    a lost lease writes nothing. Exceptions propagate (load errors
    re-queue in the drainer; everything else fails the draft)."""
    # FABRICATION GUARD (WO-01 Layer C): every tailored output is
    # checked against the source CV before anything reaches the
    # review screen. High-confidence findings REGENERATE (never strip
    # — a silently mutilated document is worse than a blocked one),
    # up to MAX_FABRICATION_RETRIES; a survivor BLOCKS the draft and
    # names the untraceable claim. Advisory findings persist for the
    # review UI and never auto-act.
    # WO-23: the check itself (source composition, Layer A, judge)
    # lives in check_package — ONE implementation shared with
    # re-check. Attestations on this draft ride along: a claim the
    # user already confirmed must not re-block a regeneration.
    from app.schemas.common import dump_json_list
    from app.services.fabrication import findings_as_json

    correction: Optional[str] = None
    retries = 0
    while True:
        kwargs = {}
        if correction:
            kwargs["correction"] = correction
        result = get_ai_service().tailor_application(
            profile_context=build_profile_context(profile),
            cv_text=profile.cv_text,
            job_description=_job_text(job),
            **kwargs,
        )
        draft.cover_letter = result["cover_letter"]
        draft.tailored_cv = result["tailored_cv"]
        draft.changes_summary = dump_json_list(result["changes_summary"])

        high, advisory = check_package(
            profile, job,
            result.get("cover_letter", ""), result.get("tailored_cv", ""),
            attested=_attested_entries(draft),
        )

        if not high:
            draft.fabrication_findings = dump_json_list(findings_as_json(advisory))
            draft.fabrication_retries = retries
            # Constraint 4 (review fix R6): fabrication_blocked is
            # never cleared on ANY recovery path — a draft that
            # blocked once keeps the block in the fabrication-rate
            # data even after a clean regeneration. It is False only
            # for drafts that never blocked (column default).
            draft.status = "ready"
            db.add(draft)
            logger.info(
                "Draft %s prepared for job %s (fabrication retries=%d, "
                "advisory=%d)", draft.id, job.id, retries, len(advisory),
            )
            return

        if retries >= MAX_FABRICATION_RETRIES:
            # WO-23: the findings PERSIST (high + advisory) — they are
            # the recovery UI's content ("Why this was blocked"), and
            # the block itself stays recorded forever.
            draft.fabrication_findings = dump_json_list(findings_as_json(
                high + advisory))
            draft.fabrication_retries = retries
            draft.fabrication_blocked = True
            draft.status = "failed"
            named = ", ".join(
                sorted({claim_text(c) for c in high})
            )
            draft.error = fabrication_block_error(profile.cv_text, high)
            db.add(draft)
            logger.warning(
                "Draft %s BLOCKED after %d retries: %s",
                draft.id, retries, named,
            )
            return

        retries += 1
        correction = (
            "Your previous output contained claims that cannot be traced "
            "to your CV and may be fabrications: "
            # Each claim is quoted (WO-19 A): it is document text, and the
            # prompt tells the model where a claim ends by its quotes.
            + ", ".join(json.dumps(value, ensure_ascii=False) for value in
                        sorted({claim_text(c) for c in high}))
            + ". Regenerate the documents WITHOUT these claims — every "
            "employer, date, credential and metric must exist in the "
            "original CV."
        )
        logger.info(
            "Draft %s: %d high-confidence fabrication findings — "
            "regenerating (attempt %d)", draft.id, len(high), retries,
        )


def save_draft_edits(
    db: Session,
    draft: ApplicationDraft,
    cover_letter: Optional[str] = None,
    tailored_cv: Optional[str] = None,
) -> ApplicationDraft:
    """Persist the user's manual edits to the package."""
    if draft.status == "submitted":
        raise DraftError("This application was already submitted")
    if cover_letter is not None:
        draft.cover_letter = cover_letter
    if tailored_cv is not None:
        draft.tailored_cv = tailored_cv
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def _validate_recheck(draft: ApplicationDraft) -> None:
    if not draft.fabrication_blocked:
        raise DraftError(
            "Only drafts blocked by the fabrication guard can be re-checked"
        )
    if draft.status != "failed":
        # Review fix R3 (2026-09-15): recovery never clears
        # fabrication_blocked, so the flag alone let a SUBMITTED draft
        # recheck back to 'ready' — and submit again, a second employer
        # email. 'sending' and 'drafting' are excluded for the same
        # reason: their owners finish first.
        raise DraftError(
            f"Only failed drafts can be re-checked — this one is "
            f"'{draft.status}'"
        )
    if not (draft.cover_letter or draft.tailored_cv):
        raise DraftError("No documents to check — regenerate the draft first")


def _recheck_into(db: Session, draft: ApplicationDraft, profile: Profile,
                  job: Optional[JobPosting] = None) -> None:
    """Run the shared guard over the draft's CURRENT text and stage the
    verdict (ready + resolved, or failed with what remains). NEVER
    commits; guard transport failures propagate (fail-closed). The
    drainer passes `job` preloaded so no lazy load re-opens a transaction
    during the judge call."""
    if job is None:
        job = draft.job
    if job is None:
        job = db.query(JobPosting).filter(JobPosting.id == draft.job_id).first()
    high, advisory = check_package(
        profile, job, draft.cover_letter, draft.tailored_cv,
        attested=_attested_entries(draft),
    )

    from app.schemas.common import dump_json_list
    from app.services.fabrication import findings_as_json

    draft.fabrication_findings = dump_json_list(findings_as_json(high + advisory))
    if not high:
        draft.status = "ready"
        draft.fabrication_resolved_at = utc_now()
        draft.error = None
        logger.info("Draft %s RECOVERED by re-check", draft.id)
    else:
        # stays failed; the panel shows only what remains
        draft.status = "failed"
        draft.error = fabrication_block_error(profile.cv_text, high)
        logger.info(
            "Draft %s re-check: %d claims still unresolved",
            draft.id, len(high),
        )
    db.add(draft)


def recheck_draft(db: Session, draft: ApplicationDraft, *, profile: Profile) -> ApplicationDraft:
    """WO-23: run the shared guard over the draft's CURRENT text, INLINE
    (user requests go through queue_recheck — WO-31).

    Clean -> 'ready' (fabrication_resolved_at set; fabrication_blocked
    STAYS true — constraint 4). Still flagged -> stays 'failed' with the
    remaining findings persisted for the recovery panel; each resolves by
    fix-in-text (edit + re-check again) or by attestation.

    The re-check is for drafts that failed the guard FIRST time round
    (owner decision 2026-09-11): edits on a draft that never failed stay
    un-checked — the guard polices AI output; what the user writes is
    theirs.
    """
    _validate_recheck(draft)
    try:
        _recheck_into(db, draft, profile)
    except Exception as e:  # noqa: BLE001 — transport failure, never a verdict
        # The user's text is already saved (save_draft_edits); only this
        # check failed. Record it, keep the draft failed, re-raise for 400.
        db.rollback()
        # J-4: the fixed message says both facts the user needs — the
        # text survived, and the check can be re-run. The guard's own
        # failure (type and text) is server-side only.
        draft.error = RECHECK_FAILED_MESSAGE
        db.add(draft)
        db.commit()
        logger.error("Draft %s re-check failed: %s: %s", draft.id,
                     type(e).__name__, e, exc_info=True)
        raise DraftError(draft.error) from e
    db.commit()
    db.refresh(draft)
    return draft


def queue_recheck(db: Session, draft: ApplicationDraft) -> ApplicationDraft:
    """WO-31: validate NOW (an invalid re-check is a 400 the user can act
    on), then enqueue the guard run. The draft stays 'failed' with its
    recovery panel while the check waits; the job state rides on the
    draft response."""
    from app.services import ai_queue

    _validate_recheck(draft)
    ai_queue.enqueue(db, user_id=draft.user_id, kind="recheck", subject_id=draft.id)
    return draft


def _norm_claim(s: str) -> str:
    return (s or "").strip().casefold()


def _resolves_finding(attested_entry: dict, finding) -> bool:
    """Does a recorded attestation resolve THIS flagged finding?

    Round 5 (per-use): a Layer A value match resolves ONLY the same USE
    — the finding's sentence must equal the attested sentence. A bare
    value match cleared uses of the value the user never saw ("40%" in
    a true sentence and in an invented one). Judge claims resolve by
    value alone (unique values, no use ambiguity). Variant findings
    from one credential sentence ("AWS Certified Solutions Architect"
    also yields "aws certified" + "certified solutions architect")
    resolve within their shared sentence by containment — containment
    WITHOUT the shared sentence is the whole-draft-override hole (a
    one-letter claim or a pasted document; review fix R2, 2026-09-15).
    """
    kind, fv, fc = _finding_view(finding)
    av = _norm_claim(str(attested_entry.get("claim", "")))
    ac = (attested_entry.get("context") or "").strip()
    nv = _norm_claim(fv)
    if not av or not nv:
        return False
    if kind == "judge":
        return av == nv
    if av == nv:
        return ac == fc  # the SAME use — value AND sentence
    return bool(ac) and bool(fc) and ac == fc and (av in nv or nv in av)


def attest_claim(db: Session, draft: ApplicationDraft, claim: str,
                 save_to_profile: bool, *, profile: Profile,
                 profile_fact: Optional[str] = None,
                 context: Optional[str] = None,
                 user_id=None,
                 defer_final_check: bool = False) -> ApplicationDraft:
    """WO-23: record the user's 'This is true — keep it' for ONE flagged
    claim. Per-claim resolution — never a whole-draft override.

    Review fixes (2026-09-15):
    - R3: only status 'failed' drafts accept attestations — a submitted
      draft must never be confirmable back to 'ready' (second send).
    - R2: the claim must EXACTLY match a currently-flagged value
      (casefolded). Variants resolve via the shared extraction sentence,
      not global containment.
    - R1: when the last unresolved claim is confirmed, the guard runs
      AGAIN on the current text before 'ready'. A draft blocked by
      Layer A was never judged (the judge only runs on a Layer-A-clean
      document), and text edited after the block was never re-checked —
      attest-ready without a final check shipped exactly that.
    - R5 (round-2 N1): the profile save takes ONLY the explicit
      profile_fact the client sends (the UI displays it in full next to
      the opt-in), bounded by the SAME 200-char bound as the profile
      editor (N2 — an attest-saved fact must never block a later
      preferences save). The backend derives nothing: confirming one
      atom of a sentence ("40%") must not vouch the sentence's other
      claims ("team of 12") into guard truth.
    - WO-31: defer_final_check (the route) commits the attestation and
      ENQUEUES the final check as a recheck job instead of calling the
      judge inline — provider load queues it, never fails the confirm.
    - N3: no blanket claim length cap — judge claim values are free
      text; EXACT match to a stored flagged value is the override gate,
      and rejecting what the guard itself listed recreates WO-23's
      original dead end.

    Round 5: confirmations are PER-USE — the claim's sentence (context)
    pins WHICH flagged use is confirmed; a value match alone would clear
    the value's other uses, in sentences the user never saw. The final
    check counts against the draft_recheck budget (it runs the judge).
    Per-draft attestations die with this text (regeneration clears
    them) and only suppress flags on THIS draft. fabrication_blocked is
    never cleared on any recovery path.
    """
    from app.schemas.common import dump_json_list, parse_json_list
    from app.services.cv_service import (
        VOUCHED_FACTS_MAX_CHARS,
        VOUCHED_FACTS_MAX_ITEMS,
    )

    if not draft.fabrication_blocked:
        raise DraftError(
            "Only drafts blocked by the fabrication guard can be attested"
        )
    attested = [a for a in parse_json_list(
        getattr(draft, "fabrication_attested", None)) if isinstance(a, dict)]
    ctx = (context or "").strip()
    if any(_norm_claim(str(a.get("claim", ""))) == _norm_claim(claim)
           and (not ctx or not a.get("context")
                or str(a.get("context")) == ctx)
           for a in attested):
        # Replayed click — idempotent no-op BEFORE the status gate: the
        # first click may have recovered the draft to 'ready' (or it may
        # since have been submitted); a replay must not error and must
        # not mutate anything.
        return draft
    if draft.status != "failed":
        raise DraftError(
            "Only failed drafts can be confirmed — this one is "
            f"'{draft.status}'"
        )
    claim = (claim or "").strip()
    if not claim:
        raise DraftError("Empty claim")

    findings = parse_json_list(draft.fabrication_findings)
    unresolved_high = [f for f in findings
                       if isinstance(f, dict) and f.get("tier") == "high"]
    candidates = [f for f in unresolved_high
                  if _norm_claim(str(f.get("value", ""))) == _norm_claim(claim)]
    if ctx:
        # Round 5: pin the USE — the finding whose sentence was shown
        candidates = [f for f in candidates
                      if (f.get("context") or "") == ctx]
    matched = candidates[0] if candidates else None
    if matched is None:
        raise DraftError(
            "That claim is not currently flagged — confirm the claims the "
            "guard listed, or fix them in the text"
        )

    saved = False
    if save_to_profile:
        fact = (profile_fact or "").strip()
        # Round-3 N1: the per-claim opt-in saves ONLY the confirmed claim
        # itself — a longer text (the finding's sentence, what the old UI
        # sent by default) carries claims the user did NOT confirm and
        # must not reach the profile or the final check's source. The
        # full sentence is a separate explicit action through the
        # profile editor, where the user reads what gets saved.
        # ONE bound with the profile editor (N2): the Profile form
        # resends the whole vouched list on every save — anything this
        # path writes must survive normalize_vouched_facts verbatim.
        if (0 < len(fact) <= VOUCHED_FACTS_MAX_CHARS
                and _norm_claim(fact) == _norm_claim(claim)):
            vouched = [str(v).strip() for v in parse_json_list(
                getattr(profile, "vouched_facts", None))]
            if (fact not in vouched
                    and len(vouched) < VOUCHED_FACTS_MAX_ITEMS):
                vouched.append(fact)
                profile.vouched_facts = dump_json_list(vouched)
                db.add(profile)
                saved = True

    attested.append({"claim": claim,
                     "context": matched.get("context") or "",
                     "kind": matched.get("kind") or "",
                     "at": utc_now().isoformat(),
                     "saved_to_profile": saved})
    draft.fabrication_attested = dump_json_list(attested)

    remaining = [f for f in unresolved_high
                 if not any(_resolves_finding(a, f) for a in attested)]
    if remaining:
        db.add(draft)
        db.commit()
        db.refresh(draft)
        return draft  # still failed — the panel lists what is left

    # R1: the last claim is confirmed — verify the CURRENT text before
    # 'ready'. The attested USES are exempted per (value, sentence);
    # anything ELSE the guard finds surfaces here. Round 5: this runs
    # the judge — it counts against the recheck budget, not the cheap
    # attest bucket.
    if user_id is not None:
        from app.core.ratelimit import enforce

        enforce(user_id, "draft_recheck")
    if defer_final_check:
        db.add(draft)
        db.commit()
        db.refresh(draft)
        return queue_recheck(db, draft)
    job: Optional[JobPosting] = draft.job
    if job is None:
        job = db.query(JobPosting).filter(JobPosting.id == draft.job_id).first()
    try:
        high, advisory = check_package(
            profile, job, draft.cover_letter, draft.tailored_cv,
            attested=attested,
        )
    except Exception as e:  # noqa: BLE001 — transport failure, never a verdict
        # J-4: same fixed message as recheck_draft's failure — the
        # attestation itself was recorded, so only the check is lost; the
        # user's text and their confirmation are both still on the draft.
        draft.error = RECHECK_FAILED_MESSAGE
        db.add(draft)
        db.commit()
        logger.error("Draft %s attest re-check failed: %s: %s", draft.id,
                     type(e).__name__, e, exc_info=True)
        raise DraftError(draft.error) from e

    from app.services.fabrication import findings_as_json

    draft.fabrication_findings = dump_json_list(findings_as_json(high + advisory))
    if not high:
        draft.status = "ready"
        draft.fabrication_resolved_at = utc_now()
        draft.error = None
        logger.info("Draft %s RECOVERED by attestation (%d claims, "
                    "guard re-run clean)", draft.id, len(attested))
    else:
        # New findings on the current text — the loop continues; the
        # user confirms or fixes these the same way.
        draft.status = "failed"
        draft.error = fabrication_block_error(profile.cv_text, high)
        logger.info("Draft %s attest re-check surfaced %d new findings",
                    draft.id, len(high))
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def _probe_apply_link(apply_url: Optional[str]) -> tuple:
    """One HEAD request against a URL (6s, redirects followed) — the
    shared engine for the hand-off warning AND the WO-22 twin re-probe.

    Returns (warning, dead_code): `warning` is the user-facing message or
    None (alive, 405, or probe noise); `dead_code` is the HTTP status ONLY
    when the outcome is the expiry class — a DEFINITE failure: 404, 410,
    or any 5xx. 401/403 get their own message and are NOT death: they
    refused the CHECK's client, not the user — bank, insurer and
    recruiter domains routinely 403 non-browser clients while serving
    browsers the same page (verified externally, ai-job-search's
    09-web-research: Barclays et al.), so reporting them as expiry is
    exactly the false alarm this probe promises never to raise, and
    triggering link recovery on them would swap a working link for a
    twin on the strength of a bot-block. The same discipline covers the
    TRANSIENT 4xx — 408 (request timeout) and 429 (rate limited) mean
    'try again', not 'gone': the warning still shows (the check DID
    fail), but no twin lookup fires and the link stays. Timeouts and
    connection errors stay silent: 'unknown' is not 'dead', and probe
    noise must never cry wolf."""
    if not apply_url:
        return None, None
    try:
        import httpx

        response = httpx.head(apply_url, follow_redirects=True, timeout=6.0)
        if response.status_code in (401, 403):
            return (
                f"Apply portal blocked our automated check (HTTP "
                f"{response.status_code}) — many employer and recruiter "
                "sites block bots while serving browsers normally. The link "
                "will likely open fine; check the page if it does not.",
                None,
            )
        if response.status_code in (408, 429):
            # The transient 4xx get their own copy (WO-22 follow-up 2):
            # 'try again', not 'expired' — an honest warning for a
            # status the portal may not repeat on the next attempt.
            transient_tail = (
                "the portal timed out. The link most likely still "
                "works; try opening it again."
                if response.status_code == 408
                else "the portal asked us to slow down. The link most "
                "likely still works; try opening it again in a minute."
            )
            return (
                f"Apply portal returned HTTP {response.status_code} "
                f"at hand-off — {transient_tail}",
                None,
            )
        if response.status_code != 405 and response.status_code >= 400:
            dead_code = (
                response.status_code
                if (
                    response.status_code in (404, 410)
                    or response.status_code >= 500
                )
                else None
            )
            return (
                f"Apply portal returned HTTP {response.status_code} at hand-off — "
                "this posting may have expired. Check the page loads before applying.",
                dead_code,
            )
    except Exception:  # noqa: BLE001 — a probe failure is context, never a submit failure
        return None, None
    return None, None


def _twin_apply_link(twin: JobPosting) -> Optional[str]:
    """The twin's probeable HTTP link: its direct apply route
    (application_url) when it has one, else its posting URL — unless that
    URL is link-degraded (an aggregator interstitial, not the employer's
    page), in which case the twin has no HTTP link here. A twin left with
    only an application_email has NO HTTP link: it cannot be probed, and
    it is handed off as an email path, never as a URL substitution
    (owner decision 2026-11-17, reversing the s1 rule)."""
    if (twin.application_url or "").strip():
        return twin.application_url.strip()
    url = (twin.url or "").strip()
    if not url:
        return None
    from app.core.dedupe import is_link_degraded

    # the degraded check is about the URL itself — an application_email
    # on the row does not make an aggregator interstitial a real page
    if is_link_degraded(url=url, application_url=None, application_email=None):
        return None
    return url


def _link_recovery_record(
    dead_url: str,
    code: int,
    source: str,
    twin_key: str,
    twin_value: str,
    note_tail: str,
) -> tuple:
    """The ONE builder for a WO-22 link-recovery hand-off: the note
    shown on the application row and the audit record stored beside it.

    `note_tail` is the note text AFTER the shared prefix, already
    formatted by the caller — it is appended verbatim, with no
    formatting of its own. Returns (note, record_json); record_json is
    json.dumps of the dict with keys in this order: dead_url, the twin
    key ('twin_url' or 'twin_email'), source, recovered_at, note. Both
    twin branches of submit_draft build their hand-off through this, so
    the two paths cannot drift apart."""
    note = f"The scraped apply link was dead (HTTP {code}) — " + note_tail
    record_json = json.dumps({
        "dead_url": dead_url,
        twin_key: twin_value,
        "source": source,
        "recovered_at": utc_now().isoformat(),
        "note": note,
    })
    return note, record_json


def _find_live_twin(db: Session, job: JobPosting) -> Optional[JobPosting]:
    """WO-22 slice s1: the cheap, local version of the reference flow's
    web search — on a DEFINITELY dead apply link, look in OUR OWN pool
    for the same job's live copy before declaring the posting expired.

    Same machinery as the WO-18 collapse, in the same order:
    title_bucket pre-filter (an (id, title) pass — full rows load only
    for the survivors) -> likely_same_job confirmation (the exact fuzzy
    gate, including ad-text identity for sister-brand re-posts)
    -> collapse_preference ranking (not degraded, direct apply route,
    higher-ranked source, direct employer, fuller text). Twins with an
    HTTP link are RE-PROBED in preference order and the first one whose
    own link is not DEFINITELY dead wins — a twin whose link is also
    dead is not a recovery, and 401/403/timeout outcomes leave it
    trusted (the same not-death semantics the original link's probe
    applies). An email-only twin (no application_url, url missing or
    link-degraded) is a recovery path too (owner decision 2026-11-17):
    it has no HTTP link to probe, and it ranks below every twin whose
    HTTP link passed the re-probe."""
    from app.core.dedupe import collapse_preference, likely_same_job, title_bucket

    bucket = title_bucket(job.title)
    if not bucket:
        return None
    # Phase 1 — the title_bucket pre-filter reads (id, title) only. The
    # bucket test never needs descriptions, and pulling the FULL rows
    # (descriptions included) of every posting in the pool is the scan's
    # whole cost; only the survivors earn a full load.
    same_bucket_ids = [
        row.id
        for row in db.query(JobPosting.id, JobPosting.title)
        .filter(JobPosting.id != job.id)
        .all()
        if title_bucket(row.title) == bucket
    ]
    if not same_bucket_ids:
        return None
    # Phase 2 — full JobPosting rows (descriptions included) for the
    # pre-filter survivors only.
    candidates: List[JobPosting] = []
    for twin in db.query(JobPosting).filter(JobPosting.id.in_(same_bucket_ids)):
        if not likely_same_job(
            title_a=job.title, company_a=job.company, location_a=job.location,
            title_b=twin.title, company_b=twin.company, location_b=twin.location,
            desc_a=job.description, desc_b=twin.description,
        ):
            continue
        candidates.append(twin)
    candidates.sort(key=lambda twin: collapse_preference(
        source=twin.source, company=twin.company, url=twin.url,
        application_url=twin.application_url,
        application_email=twin.application_email,
        description=twin.description,
    ))
    # HTTP twins first: re-probed in preference order, first one whose
    # own link is not DEFINITELY dead wins.
    for twin in candidates:
        link = _twin_apply_link(twin)
        if link is None:
            continue
        _, dead_code = _probe_apply_link(link)
        if dead_code is None:
            return twin
    # Email-only twins rank below every HTTP twin that survived the
    # re-probe: no link to probe, first in preference order wins. A
    # BLANK email (empty or whitespace-only after strip) is not an
    # email path at all (WO-22 follow-up 2) — such a twin is ignored
    # here, so it is never handed off and never recorded.
    for twin in candidates:
        if (twin.application_email or "").strip() and \
                _twin_apply_link(twin) is None:
            return twin
    return None


def submit_draft(
    db: Session,
    draft: ApplicationDraft,
    method: str,
    profile: Profile,
    *,
    user_id,
) -> Application:
    """
    Submit the reviewed package.

    - email:   sends cover letter + tailored CV PDFs (plus the original CV) via
               Resend when the job published an application email
    - browser / manual: queues as manual_pending with the apply URL; the UI
               opens the posting with the package ready to paste

    SUBMIT (double-send window): the ready->sending claim below is a
    conditional UPDATE — the rowcount is the verdict, the same atomic
    pattern as claim_hunt. Two rapid submits both read 'ready', but only
    ONE transition wins; the loser gets DraftConflictError (409 at the
    route) BEFORE any email is dispatched. The partial unique index on
    applications(draft_id) is the DB backstop for anything the claim
    cannot see.
    """
    if draft.status == "submitted":
        raise DraftConflictError("This application was already submitted")
    if draft.status == "sending":
        raise DraftConflictError("This application is already being submitted")
    if draft.status != "ready" or not draft.cover_letter:
        raise DraftError("Draft is not ready — prepare or fix it first")

    # Atomic claim: exactly one caller moves this row ready -> sending.
    # (In-memory status above is only a fast path — it can be stale in the
    # racing session; the UPDATE's WHERE clause cannot.)
    from sqlalchemy import update

    claimed = db.execute(
        update(ApplicationDraft)
        .where(ApplicationDraft.id == draft.id, ApplicationDraft.status == "ready")
        .values(status="sending")
    )
    db.commit()
    if claimed.rowcount != 1:
        db.rollback()
        db.refresh(draft)
        if draft.status == "submitted":
            # the other dispatch already finished
            raise DraftConflictError("This application was already submitted")
        raise DraftConflictError("This application is already being submitted")

    job: JobPosting = draft.job
    if job is None:
        job = db.query(JobPosting).filter(JobPosting.id == draft.job_id).first()
    # TENANCY LAYER 1: profile is a required parameter — the outbound
    # identity (sender name, attached CVs) comes from exactly the profile
    # the route resolved for the caller. This function never looks one up;
    # the optional-lookup version here is where a wrong user's CV got
    # emailed to an employer.

    target_email = job.application_email
    apply_url = job.application_url or job.url
    if method == "email" and not target_email:
        # No published email — degrade to the browser flow
        method = "browser"
    # Owner decision 2026-09-01 (beta): email apply ships from the USER'S
    # OWN connected Gmail, not a platform sender. Composio's Gmail actions
    # cannot carry our PDF attachments (s3key-only), so sending is OFF
    # until the first-party Google OAuth build lands post-beta. The gate
    # lives HERE so every caller — route, retry, script — inherits it.
    if method == "email" and not settings.EMAIL_APPLY_ENABLED:
        raise EmailApplyDisabledError(
            "Email apply is moving to your own Gmail account and returns "
            "at the end of beta — use browser or manual apply for now"
        )

    applicant = profile.full_name if profile else None
    # WO-20: a follow-up draft is honest about being one — the subject
    # is the first thing an employer reads.
    if getattr(draft, "follow_up_application_id", None):
        subject = f"Following up: {job.title}" + (f" — {applicant}" if applicant else "")
    else:
        subject = f"Application: {job.title}" + (f" — {applicant}" if applicant else "")

    # One application row per draft (unique index). A FAILED application
    # leaves the draft 'ready'; resubmitting REUSES that row — a fresh
    # insert would trip the constraint, and a duplicate history for one
    # reviewed package is a lie anyway.
    application = (
        db.query(Application).filter(Application.draft_id == draft.id).first()
    )
    if application is not None and application.status != "failed":
        _release_send_claim(db, draft, status="submitted")
        raise DraftConflictError("This application was already submitted")
    if application is None:
        application = Application(
            user_id=user_id if user_id is not None else draft.user_id,
            job_id=job.id,
            match_id=draft.match_id,
            draft_id=draft.id,
            # WO-20: chain the follow-up back to the application it pings
            follow_up_of_id=getattr(draft, "follow_up_application_id", None),
        )
        db.add(application)
    # A reused (failed-then-fixed) row keeps its original chain; a fresh
    # follow-up draft linking this row is the normal case above.
    application.follow_up_of_id = (
        application.follow_up_of_id
        or getattr(draft, "follow_up_application_id", None)
    )
    application.method = method
    application.status = "queued"
    application.error = None
    application.subject = subject
    application.body = draft.cover_letter
    application.target_email = target_email
    application.apply_url = apply_url
    try:
        db.flush()
    except IntegrityError:
        # The unique(draft_id) backstop fired: another dispatch won the
        # race (its claim preceded ours in a path the conditional UPDATE
        # could not observe). Nothing of ours was sent — the INSERT is the
        # first write of this attempt.
        db.rollback()
        db.refresh(draft)
        raise DraftConflictError("This application was already submitted")

    try:
        if method == "email":
            _send_with_pdfs(db, application, draft, job, profile)
        else:
            application.status = "manual_pending"
            # Liveness probe at hand-off (2026-08-31 incident: a
            # careerjet redirect 502'd while the original posting
            # lived at its source — the user was handed a dead link
            # under a 'sent' label). The warning rides the application
            # row: the Applications card renders `error` right beside
            # the "Open posting" link. It never blocks the hand-off.
            warning, dead_code = _probe_apply_link(apply_url)
            if warning:
                # WO-22: a DEFINITE expiry-class failure is a RECOVERY
                # problem, not a warning — look in our own pool for the
                # same job's live copy and hand off THAT link. 401/403/
                # timeout outcomes carry a warning (or nothing) but are
                # never death, so dead_code is None for them and the
                # lookup never fires.
                twin = _find_live_twin(db, job) if dead_code is not None else None
                if twin is not None:
                    twin_link = _twin_apply_link(twin)
                    if twin_link:
                        note, record_json = _link_recovery_record(
                            apply_url,
                            dead_code,
                            twin.source,
                            "twin_url",
                            twin_link,
                            "opened the original posting from "
                            f"{twin.source} instead.",
                        )
                        application.apply_url = twin_link
                        application.error = note
                        application.link_recovery = record_json
                        logger.warning(
                            "Browser hand-off %s dead (HTTP %s) — substituted "
                            "pool twin %s from %s",
                            apply_url, dead_code, twin_link, twin.source,
                        )
                    else:
                        # Email-only twin (owner decision 2026-11-17): the
                        # recovery path is the twin's application email —
                        # there is no HTTP link to substitute, so the
                        # original link stays and the row says where to
                        # apply instead.
                        twin_email = twin.application_email.strip()
                        note, record_json = _link_recovery_record(
                            apply_url,
                            dead_code,
                            twin.source,
                            "twin_email",
                            twin_email,
                            f"the original posting from {twin.source} "
                            "takes applications by email: "
                            f"{twin_email}.",
                        )
                        application.error = note
                        application.link_recovery = record_json
                        logger.warning(
                            "Browser hand-off %s dead (HTTP %s) — email-only "
                            "pool twin from %s offered (apply to %s)",
                            apply_url, dead_code, twin.source, twin_email,
                        )
                else:
                    logger.warning("Browser hand-off %s: %s", apply_url, warning)
                    application.error = warning
    except Exception:
        # _send_with_pdfs swallows its own failures onto the application
        # row; anything raised PAST it must not strand the 'sending'
        # claim (the sweep is the last resort, not the plan).
        db.rollback()
        draft.status = "ready"
        db.add(draft)
        db.commit()
        raise

    # State follows the outcome: a FAILED email send leaves the draft
    # editable, so "Finish applying" still shows it. Applied-ness is DERIVED
    # from the applications table per user — job.status is never written
    # here (it's shared across users).
    if application.status != "failed":
        draft.status = "submitted"
    else:
        draft.status = "ready"
    db.add(draft)
    db.commit()
    db.refresh(application)
    return application


def _release_send_claim(db: Session, draft: ApplicationDraft, *, status: str) -> None:
    """Leave the draft in a truthful state when a submit aborts after the
    claim (never leave 'sending' behind on a path we control)."""
    draft.status = status
    db.add(draft)
    db.commit()


def _send_with_pdfs(
    db: Session,
    application: Application,
    draft: ApplicationDraft,
    job: JobPosting,
    profile: Optional[Profile],
) -> None:
    """Attach tailored cover letter + CV PDFs (and the original CV file) and send."""
    from app.core.config import settings

    if not settings.RESEND_API_KEY or not settings.APPLY_FROM_EMAIL:
        application.status = "failed"
        # P0-6: environment-neutral — "edit backend/.env" was a dead end
        # in the Render container, exactly where this error fires.
        application.error = (
            "Email apply is not configured on this deployment "
            "(RESEND_API_KEY / APPLY_FROM_EMAIL missing) — contact the "
            "operator, or use 'Apply in browser'"
        )
        return

    # P1-3(c): the per-account daily ceiling on employer emails — checked
    # BEFORE any attachment work or dispatch. The shared APPLY_FROM_EMAIL
    # domain carries every user's deliverability; one runaway account
    # must not burn it.
    from app.core.ratelimit import enforce

    enforce(application.user_id, "send_daily")

    import base64
    import os

    try:
        import resend

        applicant = profile.full_name if profile else None
        attachments = []
        os.makedirs(DRAFT_DIR, exist_ok=True)
        # WO-21: the ONLY build entry into the send — each document is
        # text-layer-verified inside the wrapper, and a broken one raises
        # PdfTextLayerError (handled below) BEFORE anything is dispatched.
        for filename, blob in pdf_service.send_attachment_pdfs(
            draft.cover_letter or "", draft.tailored_cv or "", applicant
        ):
            attachments.append(
                {"filename": filename, "content": base64.b64encode(blob).decode("utf-8")}
            )

        # Also attach the original CV PDF when available (storage-aware).
        # P1-5b: the DRAFT's snapshot decides which CV is "original" — this
        # package was tailored against THAT file. Reading the profile's
        # CURRENT path here is how a re-upload mid-review produced
        # CV-old-tailored documents mailed with CV-new attached. Legacy
        # drafts (NULL snapshot) fall back to the current path.
        from app.services.storage import read_cv_at_path

        original_cv_path = draft.cv_file_path or (
            profile.cv_file_path if profile else None
        )
        original_cv = read_cv_at_path(original_cv_path)
        if original_cv is None:
            # 2026-10-30 audit (D1): the user approved a send of THREE
            # attachments. The old `if original_cv:` silently shipped
            # two, marked the application 'sent', and left no trace —
            # the user believes the employer has their original CV.
            # Raising here lands in the except below: failed, retryable,
            # nothing dispatched. J-2: the typed exception carries its
            # own advice branch (re-upload) — the raised text itself is
            # server-side only.
            raise OriginalCvUnreadableError(
                "Original CV file could not be read — nothing was sent"
            )
        attachments.append(
            {
                "filename": (profile.cv_file_name if profile else None) or "CV.pdf",
                "content": base64.b64encode(original_cv).decode("utf-8"),
            }
        )

        resend.api_key = settings.RESEND_API_KEY
        from_email = (
            f"{applicant} <{settings.APPLY_FROM_EMAIL}>" if applicant else settings.APPLY_FROM_EMAIL
        )
        params: dict = {
            "from": from_email,
            "to": [application.target_email],
            "subject": application.subject,
            "text": draft.cover_letter or "",
            "attachments": attachments,
        }
        # P1-1: applications go out from the SHARED APPLY_FROM_EMAIL —
        # without reply_to an employer's answer (the interview invitation)
        # lands in the operator's inbox and never reaches the applicant.
        if profile is not None and getattr(profile, "email", None):
            params["reply_to"] = profile.email
    except pdf_service.PdfTextLayerError as e:
        # WO-21: a document the employer's ATS parser cannot read is a
        # FAILED send, not a degraded one — block before dispatch with
        # the user-facing reason on the application row.
        application.status = "failed"
        application.error = str(e)
        logger.error("PDF text-layer verification failed — send blocked: %s", e)
        return
    except OriginalCvUnreadableError as e:
        # J-2: the send never left — the message says what to do first
        # (re-upload), because a plain retry would fail the same way.
        application.status = "failed"
        application.error = CV_UNREADABLE_MESSAGE
        logger.error(
            "Tailored application send aborted — original CV unreadable "
            "(%s): %s", type(e).__name__, e, exc_info=True,
        )
        return
    except Exception as e:
        # J-2: the failure fired BEFORE anything was dispatched, so
        # "the email was not sent" is the truth. The exception's text
        # and type are server-side knowledge — logged with the
        # traceback, never copied into the error column.
        application.status = "failed"
        application.error = SEND_FAILED_MESSAGE
        logger.error(
            "Tailored application send failed before dispatch (%s): %s",
            type(e).__name__, e, exc_info=True,
        )
        return

    # The dispatch itself. J-6: only a rejection Resend ANSWERED proves
    # nothing was accepted — a timeout or a dropped connection may have
    # delivered, so the message claims no more than is known.
    # J-8: the key covers every value in `params` (see _idempotency_key),
    # and the dispatch refuses to go out without one.
    try:
        email = _resend_send(
            resend, params, _idempotency_key(application.id, params)
        )
    except Exception as e:
        application.status = "failed"
        application.error = _dispatch_error_message(e)
        logger.error(
            "Tailored application send failed (%s): %s",
            type(e).__name__, e, exc_info=True,
        )
        return
    application.status = "sent"
    application.sent_at = utc_now()
    logger.info("Tailored application sent to %s (id=%s)", application.target_email, email.get("id"))
