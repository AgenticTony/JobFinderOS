"""Matches API — AI match results, recommendations, and the approval workflow."""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import get_authenticated_user, owns_or_404
from app.core.config import settings
from app.core.database import get_db, release_transaction
from app.core.ratelimit import enforce
from app.crud import get_match, list_matches, set_match_decision
from app.models import User
from app.schemas.match import MatchDecision, MatchResponse, MatchWithJobResponse

logger = logging.getLogger(__name__)
router = APIRouter()

VALID_TIERS = {"excellent_match", "good_match", "stretch", "poor_match"}


def _caller_languages(db: Session, user: User) -> list:
    """WO-19 part C: the caller's declared languages, read from the
    ACTIVE profile ONCE per request (no profile means an empty list).
    Feeds the read-time language-requirement note only."""
    from app.schemas.common import parse_json_list
    from app.services.cv_service import get_active_profile

    profile = get_active_profile(db, user_id=user.id)
    return parse_json_list(profile.languages) if profile else []


@router.get("/", response_model=list[MatchWithJobResponse])
async def get_matches(
    tier: str | None = None,
    recommendation: str | None = None,
    min_score: int = Query(0, ge=0, le=100),
    pending_only: bool = False,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
):
    if tier and tier not in VALID_TIERS:
        raise HTTPException(status_code=400, detail=f"tier must be one of {sorted(VALID_TIERS)}")
    matches = list_matches(
        db, tier, recommendation, min_score, pending_only, limit, offset, user_id=user.id
    )
    user_languages = _caller_languages(db, user)
    return [
        MatchWithJobResponse.from_orm_match(m, user_languages=user_languages)
        for m in matches
    ]


@router.get("/{match_id}", response_model=MatchWithJobResponse)
async def get_match_detail(
    match_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
):
    match = get_match(db, match_id)
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    owns_or_404(match.user_id, user, "Match")
    user_languages = _caller_languages(db, user)
    return MatchWithJobResponse.from_orm_match(
        match, user_languages=user_languages)


@router.post("/{match_id}/decision", response_model=MatchResponse)
async def decide(
    match_id: int,
    payload: MatchDecision,
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
):
    """
    The approval workflow: approve or reject a recommendation.
    Approved jobs become eligible for application.
    """
    if payload.decision not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail="decision must be 'approved' or 'rejected'")

    match = get_match(db, match_id)
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    owns_or_404(match.user_id, user, "Match")

    match = set_match_decision(db, match, payload.decision)
    return MatchResponse.from_orm_match(match)


@router.post("/run")
async def run_matching(
    background: BackgroundTasks,
    # WO-14: both scoring routes bound at the SERVER max — the two old
    # ceilings (100 here, MAX on /pipeline/run) disagreed for the same
    # underlying spend. run_matching now clamps structurally too, so
    # this Query bound is defence-in-depth, not the only defence.
    limit: int | None = Query(None, ge=1, le=settings.MAX_JOBS_PER_MATCH_RUN),
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
):
    """
    Run AI matching of unmatched jobs against the active profile.
    Runs in the background; poll GET /matches/ for results.

    WO-14 D3: a user already at their daily scoring cap gets the message
    HERE, synchronously — a background no-op would look like a silent
    empty queue.
    """
    from app.core.database import SessionLocal
    from app.services import matcher_service as svc
    from app.services.cv_service import get_active_profile

    enforce(user.id, 'match_run')
    if not get_active_profile(db, user_id=user.id):
        raise HTTPException(status_code=400, detail="Upload a CV before running matching")

    if not settings.BETA_UNCAPPED_HUNTS:
        scored, allowance = svc.daily_scoring_state(db, user_id=user.id)
        if scored >= allowance:
            return {
                "status": "daily_cap_reached",
                "message": svc.daily_cap_message(scored, allowance),
            }

    def _task():
        task_db = SessionLocal()
        # WO-04/MIG-WO3 review (2026-09-09): stamp the caller onto the
        # request context INSIDE the task so ai_service attributes its
        # ai_usage rows. This contextvar is a COST LABEL and NOTHING
        # ELSE — RLS never reads it (the tenancy key is session.info
        # ['rls_sub'], set from verified claims; and this task's session
        # is a SERVICE session anyway, where RLS is not enforced).
        # Tenancy here rests on the keyword-only user_id threading below.
        from app.services.ai_service import current_user_id

        ctx_token = current_user_id.set(user.id)
        try:
            # TENANCY LAYER 1: resolve the caller's profile HERE (on this
            # task's own session) and inject it — run_matching never
            # resolves identity itself.
            task_profile = get_active_profile(task_db, user_id=user.id)
            if not task_profile:
                logger.info("Background matching skipped: no profile for user %s", user.id)
                return
            summary = svc.run_matching(
                task_db,
                # None (no ?limit=) reaches the service so the beta
                # uncapped default (drain the candidate window)
                # applies; an explicit ?limit= is honoured as asked.
                limit=limit,
                profile=task_profile,
                max_seconds=settings.MATCH_TIME_BUDGET_SECONDS,
                user_id=user.id,
            )
            logger.info("Background matching finished: %s", summary)
        finally:
            current_user_id.reset(ctx_token)
            task_db.close()

    # The background task uses its OWN session; this request's session
    # (SELECT profiles above) would otherwise stay "idle in transaction"
    # for the whole matching run — FastAPI keeps yield-dependencies open
    # until background tasks finish (measured, 0.141).
    release_transaction(db)
    background.add_task(_task)
    return {"status": "started", "message": "Matching running in background — refresh matches shortly"}
