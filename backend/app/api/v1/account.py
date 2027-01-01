"""Account API — GDPR erasure (right to be forgotten) and export."""

import base64
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_authenticated_user
from app.core.database import SessionLocal, get_db, release_transaction
from app.models import (
    AIUsage,
    Application,
    ApplicationDraft,
    MatchResult,
    Profile,
    User,
)
from app.schemas.common import parse_json_list
from app.services.cv_service import get_active_profile
from app.services.storage import read_original_cv
from app.users import WaitingPerson, get_authenticated_user_or_waiting

logger = logging.getLogger(__name__)
router = APIRouter()


# A PLAIN def, and it must stay one: FastAPI runs it on a worker thread.
# As an async def it awaited nothing, so the Supabase call and the DB
# work ran on the event loop: every other request stood still for their
# duration, and once their auth had drained the pool (5 + 10) this
# route's own service session waited 30 s for a connection on the
# blocked loop — 500 after the identity was already deleted.
@router.delete("/account/delete", status_code=200)
def delete_account(
    db: Session = Depends(get_db),
    user: "User | WaitingPerson" = Depends(get_authenticated_user_or_waiting),
):
    """Erase the account and every personal row: the Supabase identity,
    profile (+CV file), matches, drafts, applications, then the user row —
    plus outcome_proposals, gmail_scan_state, feedback, ai_usage,
    ai_jobs and manual_job_creators, every table that points at the
    person.
    Job postings are shared scraped data and stay (their creator rows go;
    after erasure no user is exempted from the scope gate for those jobs).
    Composio connections
    are keyed by user id and become orphaned on Composio's side —
    teardown lands with the Composio send-path work (noted, not silently
    claimed).

    Launch gate (launch-plan.md §0.3): this is the ONE route a person
    still WAITING for a seat can use. Their erasure is the same order in
    miniature — identity first (failure 503s with nothing changed, place
    kept), then the single local fact that exists (the waitlist row:
    left_at set, never deleted, so nobody behind shifts). After that
    their still-valid token meets 401 everywhere, this route included.
    The self-race is closed under the ADMISSION lock: if the person's
    other request wins a seat inside this route's identity-erase window,
    the local half notices (see _leave_waitlist) and runs the
    seat-holder's erasure over the account that appeared — a 200
    'erased' never leaves a live users row behind.

    ORDER (review round 2, 2026-09-08 — the retry path is the design
    constraint): the Supabase identity dies FIRST (email + password hash
    live there; erasure without it is incomplete; its failure 503s with
    nothing deleted). The local cascade then runs in IDEMPOTENT steps —
    children, telemetry, CV files — with the users row still ACTIVE, so
    ANY failure in this window leaves the caller able to authenticate
    and RETRY the endpoint to convergence (deletes no-op, the identity
    delete treats 404 as success). The TOMBSTONE is the last durable
    step: it is what revokes the token window (~1h access-token expiry
    after the identity dies), and applying it earlier would cut the
    retry path the whole ordering exists to keep. A failure after the
    identity delete raises 500 AND fires a critical operator alarm —
    that gap is exactly the state an operator must reconcile, never a
    silent one.
    """
    uid = user.id

    from app.services import supabase_admin

    if not supabase_admin.delete_user(str(uid)):
        raise HTTPException(
            status_code=503,
            detail="Identity erasure is temporarily unavailable — no data "
            "has been deleted yet; please retry shortly",
        )

    try:
        if isinstance(user, WaitingPerson):
            upgraded = _leave_waitlist(db, uid)
            if upgraded is None:
                # True of what happened: the person LEFT the queue (the
                # row stays as a tombstone with left_at set, so nobody
                # re-queues) — their login and personal data are deleted.
                return {
                    "status": "erased",
                    "detail": "You have left the waiting list. Your login and "
                    "all personal data have been deleted.",
                }
            # Admitted mid-erasure (the self-race): they HAVE an account
            # now, and the identity above is already gone — erase it like
            # any seat holder's.
            user = upgraded
        _erase_local_rows(db, user, uid, user.email)
    except Exception:
        # The identity is gone; the local half did not complete. The
        # user CAN still retry (row not yet tombstoned) — but if they
        # never do, personal rows outlive their identity with no signal.
        # Loud, always: logger.critical + Sentry (when configured).
        logger.critical(
            "GDPR erasure INCOMPLETE for user=%s: Supabase identity deleted, "
            "local cascade failed — user can retry; operator must verify "
            "convergence if they do not",
            uid, exc_info=True,
        )
        try:
            import sentry_sdk

            sentry_sdk.capture_message(
                f"GDPR erasure incomplete: local cascade failed for {uid}"
            )
        except Exception:  # noqa: BLE001 — telemetry must never mask the 500
            pass
        raise
    return {
        "status": "erased",
        "detail": "Your account and all personal data have been deleted.",
    }


def _erase_local_rows(db: Session, user: User, uid, user_email: str) -> None:
    """The idempotent local half of erasure, in retry-safe order:
    remember CV keys → children → telemetry → commit → CV files →
    tombstone."""
    # Same request-scoped session the dependency used — no re-fetch
    # needed since MIG-WO2 (auth no longer runs on a second session).
    profile = get_active_profile(db, user_id=uid)

    # P1-5a: EVERY CV object of this user must go — the profile's current
    # path AND every distinct draft snapshot path. Drafts keep their
    # snapshot file alive past a re-upload (their package still needs its
    # original CV); collecting them BEFORE the rows are deleted is what
    # makes erasure complete instead of orphan-permitting.
    cv_paths = set()
    if profile and profile.cv_file_path:
        cv_paths.add(profile.cv_file_path)
    for (snap,) in (
        db.query(ApplicationDraft.cv_file_path)
        .filter(
            ApplicationDraft.user_id == uid,
            ApplicationDraft.cv_file_path.isnot(None),
        )
        .distinct()
        .all()
    ):
        cv_paths.add(snap)

    # The keys are remembered BEFORE the rows that hold them die —
    # pending_file_deletions, on the SERVICE session, each key in its own
    # committed write (app/services/file_deletions.py). Once the rows
    # below are gone nothing anywhere points at these files, so a file
    # that cannot be deleted would be an unaddressable orphan while the
    # route answered 'erased'; remembered, the person's next erasure call
    # retries it. Nothing has been deleted yet, so a failure here leaves
    # the person exactly as they were — remembering may not happen after
    # the fact, because there may be no 'after'. It also may not happen
    # inside the row transaction below: this request session holds the
    # database's write lock from the first delete to its commit, and the
    # service session's write would deadlock against it on SQLite.
    from app.services.file_deletions import remember_pending_deletions

    # The remembering opens a second session on the pool (5 + 10) while the
    # reads above leave the request session holding a connection: fifteen
    # erasures at once each held one, waited 30 s for another, and answered 500.
    release_transaction(db)
    remember_pending_deletions(uid, cv_paths)

    # DELETE ORDER MATTERS (P0-2, live-confirmed): applications reference
    # drafts AND matches (draft_id, match_id), drafts reference matches
    # (match_id). Those FKs are NOT DEFERRABLE with no ON DELETE action,
    # so deleting parents first raises IntegrityError -> 500 -> rollback
    # that keeps EVERY personal row. Children first, always:
    # applications -> drafts -> matches -> profiles -> user.
    # Erasure-completeness round: three more tables point at the person —
    # outcome_proposals (application_id is NOT NULL with no ON DELETE
    # action, so it must die BEFORE applications), gmail_scan_state and
    # feedback (user_id only). Same commit, same retry-safe window.
    # WO-31: queued AI work dies first — the users row is TOMBSTONED, not
    # deleted, so the FK's ON DELETE CASCADE never fires. A suggest
    # result is CV-derived; an in-flight job's result is dropped by its
    # handler (draft/user gone), never written.
    from app.models import (
        AIJob,
        Feedback,
        GmailScanState,
        ManualJobCreator,
        OutcomeProposal,
    )

    db.query(AIJob).filter(AIJob.user_id == uid).delete(synchronize_session=False)

    # The follow-up cycle (applications.draft_id ->
    # application_drafts.follow_up_application_id -> applications,
    # models/draft.py) is broken HERE, before applications go: the FK is
    # nullable, so nulling the user's drafts' back-pointers inside this
    # same commit lets both tables delete children-first without a schema
    # change. A user holding a follow-up draft otherwise fails on
    # Postgres AFTER the identity is already gone.
    db.query(ApplicationDraft).filter(ApplicationDraft.user_id == uid).update(
        {ApplicationDraft.follow_up_application_id: None},
        synchronize_session=False,
    )
    outcome_proposals = (
        db.query(OutcomeProposal)
        .filter(OutcomeProposal.user_id == uid)
        .delete(synchronize_session=False)
    )
    scan_states = db.query(GmailScanState).filter(
        GmailScanState.user_id == uid
    ).delete(synchronize_session=False)
    feedback = db.query(Feedback).filter(Feedback.user_id == uid).delete(
        synchronize_session=False
    )
    # REG3: the creator link is personal (it exempts THIS user's manual
    # jobs from the scope gate), so it dies with the account — on this
    # same request session and in this same children-first commit. The
    # JOB rows are shared and stay; with the link gone, no user is
    # exempted for them. The users FK carries no ON DELETE action on
    # purpose (the tombstone below never fires one), which is exactly why
    # this explicit delete is here.
    manual_creators = db.query(ManualJobCreator).filter(
        ManualJobCreator.user_id == uid
    ).delete(synchronize_session=False)
    applications = db.query(Application).filter(Application.user_id == uid).delete()
    drafts = db.query(ApplicationDraft).filter(ApplicationDraft.user_id == uid).delete()
    matches = db.query(MatchResult).filter(MatchResult.user_id == uid).delete()
    profiles = db.query(Profile).filter(Profile.user_id == uid).delete()

    # ai_usage rows are user-linked telemetry (no FK — a plain user_id
    # column), which is why erasure missed them. Retention decision for a
    # pre-beta product: DELETE them with the account. The table exists for
    # cost accounting and residency audits of LIVE accounts; once the
    # account is erased there is no lawful basis to keep per-user call
    # history, and aggregate cost trends survive via every other user's
    # rows. Revisit only if a retention obligation (e.g. invoicing law)
    # appears — until then, account death takes its telemetry.
    ai_usage = db.query(AIUsage).filter(AIUsage.user_id == uid).delete()

    # Children + telemetry first, users row still intact (ACTIVE) — see
    # the route docstring: this commit must leave a retryable state.
    db.commit()

    # CV file removal AFTER the commit (the live P1-5a law: a failed row
    # transaction must never leave a LIVE user with a deleted CV — the
    # regression test test_failed_erasure_never_destroys_the_cv_file
    # pins this). Review round 3 hardened the other side: a storage
    # failure here would previously warn-and-continue into the
    # tombstone, converging to a silent wrong "erased" with the CV
    # surviving in the bucket and the rows gone. Instead it FAILS LOUDLY
    # before the tombstone: the route's alarm wrapper fires (critical +
    # Sentry) with the exact surviving object keys in the message.
    #
    # The retry is a real retry now: the keys are remembered, so this
    # loop covers the paths collected above AND everything a re-upload
    # (or an earlier failed erasure) left behind — this person's, never
    # anyone else's. A key leaves the table only when its file is
    # deleted or the storage service says the object does not exist
    # (delete() -> False), which is why a file that is already missing
    # does not stop the erasure.
    from app.services.file_deletions import forget_pending_deletion, pending_deletions
    from app.services.storage import get_storage

    deleted_files = 0
    failed_paths = []
    for cv_path in sorted(pending_deletions(uid)):
        try:
            if get_storage().delete(cv_path):
                deleted_files += 1
        except Exception:
            failed_paths.append(cv_path)
            logger.warning("GDPR delete: CV removal failed for %s", cv_path)
        else:
            # Gone, or never there — either way nothing is pending.
            forget_pending_deletion(uid, cv_path)
    if failed_paths:
        raise RuntimeError(
            f"CV object deletion failed — surviving storage keys: "
            f"{sorted(failed_paths)} (they stay remembered in "
            "pending_file_deletions; the person's next erasure call "
            "retries them, and the operator may purge them directly)"
        )

    # The users row becomes a TOMBSTONE — the LAST durable step (route
    # docstring: it revokes the token window, so it must not precede
    # anything a retry needs to re-reach). Supabase access tokens stay
    # signature-valid up to ~1h after the identity dies, and a
    # hard-deleted row meant one post-erasure request resurrected a
    # ghost mirror — re-creating the Profile AND re-firing the onboarding
    # drip at the erased address. The tombstone (redacted email,
    # is_active=False) turns that window into 401s (get_authenticated_
    # user) and carries no personal data: email is a non-deliverable
    # sentinel, display_name nulled, every FK child already deleted.
    # Launch gate (launch-plan.md §0.3): the tombstone write now runs on
    # the SERVICE session. `users` carries no INSERT/UPDATE grant for the
    # authenticated role anymore (rls_sql revokes both — the Data API
    # round the signup cap), so a request-session UPDATE would die with
    # permission denied on Postgres; the table owner (SessionLocal)
    # bypasses RLS and holds the grant. Same statement, same step in the
    # order, same failure handling — an exception here still leaves the
    # route's alarm path with a retryable, un-tombstoned row.
    svc = SessionLocal()
    try:
        tombstone = svc.get(User, uid)
        if tombstone is not None:
            tombstone.email = f"erased-{uid}@deleted.invalid"
            tombstone.display_name = None
            tombstone.is_active = False
            svc.commit()
    finally:
        svc.close()

    from app.core.ratelimit import clear_user
    clear_user(uid)
    # MIG-WO2: the email-keyed auth-bucket purge died with those buckets
    # (signup/login moved to Supabase); clear_user above covers every
    # surviving per-user spend key.
    # Beta onboarding drip (2026-09-03): the Resend contact (if one was
    # created at signup) must die with the account or the daily series
    # keeps emailing a deleted user. Best-effort — erasure completes
    # regardless; NOT gated on ONBOARDING_EMAILS_ENABLED because contacts
    # may predate a flag flip.
    try:
        from app.services import onboarding_service

        onboarding_service.remove_contact(user_email)
    except Exception:  # noqa: BLE001 — never block erasure over email
        logger.exception("onboarding: contact cleanup failed for user=%s", uid)
    # The USER ID names the account in every erasure record — never the
    # email address (the id is what an operator joins on anyway, and the
    # address is the personal data being erased).
    logger.info(
        "GDPR erasure: user=%s — %d matches, %d drafts, %d applications, "
        "%d profiles, %d ai_usage rows, %d outcome_proposals, %d feedback, "
        "%d gmail_scan_state, %d manual_job_creators, %d CV file(s)",
        uid,
        matches,
        drafts,
        applications,
        profiles,
        ai_usage,
        outcome_proposals,
        feedback,
        scan_states,
        manual_creators,
        deleted_files,
    )


def _leave_waitlist(db: Session, uid) -> "User | None":
    """The waiting person's local half of erasure (launch-plan.md §0.3).

    No personal rows exist yet — no users row, no Profile, no CV — so the
    only local fact is the waitlist row, and it becomes a TOMBSTONE
    exactly like the users row does for a seat holder: left_at set, never
    deleted. Deleting the row would shift everyone behind up a position
    and then hand the uid a fresh place on its next request; the tombstone
    instead makes that request 401 (app.services.signup_gate checks it
    before the cap) and leaves the queue's ordering intact — the people
    behind still move up one because position counts only rows ahead with
    left_at NULL.

    The check and the tombstone run on the SERVICE session
    (signup_waitlist is a locked service table — no grant, no policy, so
    no request session can write it) UNDER the admission lock, the same
    single door every first sign-in goes through. That closes the
    self-race: either this tombstone commits first and the concurrent
    first sign-in re-reads left_at under the lock and 401s, or the sign-in
    commits first and THIS sees the users row it created — in which case
    the person was admitted while their erasure was in flight, and the
    User is returned for the caller to run the seat-holder's erasure over
    (the identity is already gone; leaving that row live would survive a
    200 'erased' with the person's real email in it).

    Idempotent — a row with left_at already set is left as-is.
    """
    from app.core.timeutil import utc_now
    from app.models import SignupWaitlist
    from app.services.signup_gate import take_admission_lock

    svc = SessionLocal()
    try:
        take_admission_lock(svc)
        if svc.get(User, uid) is not None:
            # Admitted mid-erasure: release the lock (the cascade the
            # caller is about to run needs no admission lock — the row
            # exists and stays) and hand the seat-holder's path the
            # account, re-fetched on the caller's request session.
            svc.rollback()
            return db.get(User, uid)
        row = (
            svc.query(SignupWaitlist)
            .filter(
                SignupWaitlist.supabase_uid == uid,
                SignupWaitlist.left_at.is_(None),
            )
            .one_or_none()
        )
        if row is not None:
            row.left_at = utc_now()
            svc.commit()  # durable tombstone; releases the lock
        else:
            svc.rollback()  # nothing to write — just release the lock
        return None
    finally:
        svc.close()


@router.get("/account/export")
async def export_account(
    db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)
):
    """GDPR data portability: everything we hold about the caller."""
    uid = user.id
    profile = get_active_profile(db, user_id=uid)

    def match_row(m):
        # reasoning + skill lists are an AI assessment OF THE PERSON —
        # core Art. 15 data, not internals (external verification pass 2).
        return {
            "job_id": m.job_id,
            "score": m.score,
            "tier": m.tier,
            "recommendation": m.recommendation,
            "reasoning": m.reasoning,
            "matched_skills": parse_json_list(m.matched_skills),
            "missing_skills": parse_json_list(m.missing_skills),
            "transferable_skills": parse_json_list(m.transferable_skills),
            "decision": m.decision,
            "dismissed_reason": m.dismissed_reason,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }

    def draft_row(d):
        # The user's own content: the tailored package they reviewed and
        # (usually) edited. Portability covers it verbatim.
        return {
            "job_id": d.job_id,
            "status": d.status,
            "cover_letter": d.cover_letter,
            "tailored_cv": d.tailored_cv,
            "changes_summary": d.changes_summary,
            # WO-23 (review fix R7): the claims the user personally
            # confirmed on this draft — user-provided data, portable.
            "fabrication_attested": getattr(d, "fabrication_attested", None),
            "created_at": d.created_at.isoformat() if d.created_at else None,
        }

    def app_row(a):
        # subject/body/target_email are the user's outbound content and the
        # address they sent it to — core portability data, not internals.
        return {
            "job_id": a.job_id,
            "method": a.method,
            "status": a.status,
            "subject": a.subject,
            "body": a.body,
            "target_email": a.target_email,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }

    # The CV is the document the user gave us — Art. 15/20 portability
    # covers it verbatim (external verification pass 2 found it absent).
    # The text is always included; the original PDF bytes are embedded
    # base64 best-effort (storage hiccup must not fail the export).
    cv_file_b64 = None
    if profile:
        try:
            cv_bytes = read_original_cv(profile)
            if cv_bytes:
                cv_file_b64 = base64.b64encode(cv_bytes).decode("ascii")
        except Exception:  # noqa: BLE001 — best-effort; text below is the data
            logger.warning("GDPR export: CV file read failed for %s", uid)

    def usage_row(u):
        # ai_usage: the user's own activity telemetry (which AI ran, when,
        # what it cost). Erasure deletes these; export shows them while live.
        return {
            "kind": u.kind,
            "model": u.model,
            "endpoint": u.endpoint,
            "prompt_tokens": u.prompt_tokens,
            "cached_tokens": u.cached_tokens,
            "completion_tokens": u.completion_tokens,
            "cost_usd": (u.cost_usd / 1_000_000) if u.cost_usd is not None else None,
            "created_at": u.created_at.isoformat() if u.created_at else None,
        }

    return {
        "account": {"id": str(uid), "email": user.email, "created_at": user.created_at.isoformat() if user.created_at else None},
        "profile": {
            "full_name": profile.full_name,
            "email": profile.email,
            "phone": profile.phone,
            "location": profile.location,
            "country": profile.country,
            "region": profile.region,
            "municipality": profile.municipality,
            "languages": profile.languages,
            # WO-23 (review fix R7): user-entered facts — portability
            # covers them like every other field the user typed.
            "vouched_facts": profile.vouched_facts,
            "search_queries": profile.search_queries,
            "cv_file_name": profile.cv_file_name,
            "cv_text": profile.cv_text,
            "cv_file_b64": cv_file_b64,
            "created_at": profile.created_at.isoformat() if profile.created_at else None,
        }
        if profile
        else None,
        "matches": [
            match_row(m)
            for m in db.query(MatchResult).filter(MatchResult.user_id == uid).all()
        ],
        "drafts": [
            draft_row(d)
            for d in db.query(ApplicationDraft).filter(ApplicationDraft.user_id == uid).all()
        ],
        "applications": [
            app_row(a)
            for a in db.query(Application).filter(Application.user_id == uid).all()
        ],
        "ai_usage": [
            usage_row(u)
            for u in db.query(AIUsage).filter(AIUsage.user_id == uid).order_by(AIUsage.created_at).all()
        ],
    }
