"""
Auth layer — MIG-WO2: Supabase Auth JWT verification (no fastapi-users).

The browser talks to Supabase Auth directly (sign-up, sign-in, password
reset, email verification — all hosted, all native). This module is the
backend's half: verify the Bearer token against the project's JWKS and
resolve it to a User row.

JWKS, not a shared secret: this project (created 2026-08) signs with an
asymmetric ES256 key published at
  {SUPABASE_URL}/auth/v1/.well-known/jwks.json
(live-verified 2026-09-08: one EC key, alg ES256 — NOT the RS256 that
MIGRATION.md's 2026-08-27 doc check assumed; the algorithm is read from
the key, never hardcoded). Verification is pure CPU — no call to the
Auth server, no secret on our side.

Mirror rows: Supabase owns identities; the `users` table remains the FK
anchor for profiles/matches/drafts/applications. get_authenticated_user
upserts the mirror on first sight (id + email from the token claims) and
runs the registration side-effects that fastapi-users' on_after_register
hook used to own (Profile row + onboarding drip).

Deleted with this module's fastapi-users past: the three auth routers
(register/login/users — Supabase's hosted pages+API own those flows),
the async engine + ASYNC_DATABASE_URL dual-database machinery (it existed
ONLY for fastapi-users' async adapter), the P1-7 token_version
revocation scheme (Supabase terminates sessions on password change —
doc-verified 2026-09-08; the column itself was dropped 2026-09-09
after the verified cutover), and the auth signup hardening (password
policy and auth rate limits live in Supabase's service now).
"""

import logging
import threading
import time
import uuid
from typing import Optional

import httpx
import jwt as pyjwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models import User

logger = logging.getLogger(__name__)

# Token checks (Supabase access tokens: iss is the auth base URL, aud is
# the role claim audience; exp is enforced by PyJWT with a small skew
# allowance for the API server's clock).
AUDIENCE = "authenticated"
ISSUER = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1"
CLOCK_SKEW_SECONDS = 30

# JWKS cache. Keys rotate rarely; refresh when a token names a kid we
# don't have (rotation moment) or the cache goes stale.
#   - The rotation refresh is THROTTLED (_JWKS_REFRESH_COOLDOWN): an
#     unauthenticated caller can put a random kid in a token, and
#     without a throttle each such request would drop the shared cache
#     and issue a wire fetch — hammering Supabase and the process. The
#     throttle is deliberately SHORT (10s): it must also let a REAL
#     Supabase key rotation through quickly, or every validly-signed
#     token 401s until it expires — the mass-sign-out this module
#     elsewhere works to avoid (review round 2, 2026-09-08). 10s bounds
#     garbage hammering to ~6 fetches/min while costing a rotation at
#     most 10s of rejections.
#   - A failed refetch SERVES THE STALE CACHE: signing keys rotate
#     rarely, so keys that verified every token a minute ago still
#     verify them now — a JWKS outage must not take the API down with
#     valid keys sitting in memory.
_JWKS_TTL_SECONDS = 3600
_JWKS_REFRESH_COOLDOWN_SECONDS = 10
_jwks_lock = threading.Lock()
_jwks_cache: dict = {}
_jwks_fetched_at: float = 0.0
_jwks_refresh_attempt_at: float = 0.0


def fetch_jwks() -> dict:
    """Fetch (and cache) the project's public signing keys.

    Module-level and single-point so tests can monkeypatch it with a
    fixture keypair (see conftest.py) — nothing else in the app performs
    this fetch. The HTTP call runs OUTSIDE the lock (a slow endpoint
    must not serialize every authenticated request behind one blocking
    call), and a failed refetch falls back to the stale cache — with NO
    cache at all the failure propagates to the caller, which maps it to
    503: a Supabase blip must not masquerade as bad credentials.
    """
    global _jwks_cache, _jwks_fetched_at
    with _jwks_lock:
        now = time.monotonic()
        if _jwks_cache and now - _jwks_fetched_at < _JWKS_TTL_SECONDS:
            return _jwks_cache
        stale = _jwks_cache
    url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
    try:
        resp = httpx.get(url, timeout=10)
        resp.raise_for_status()
        fresh = resp.json()
    except Exception:
        if stale:
            logger.warning(
                "JWKS refetch failed — serving the stale cached keys"
            )
            return stale
        raise
    with _jwks_lock:
        _jwks_cache = fresh
        _jwks_fetched_at = time.monotonic()
        return _jwks_cache


def _invalidate_jwks_cache() -> None:
    """Drop the cache for a rotation refresh — with a cooldown, so
    garbage-kid tokens cannot make the process hammer the wire."""
    global _jwks_cache, _jwks_refresh_attempt_at
    with _jwks_lock:
        now = time.monotonic()
        if now - _jwks_refresh_attempt_at < _JWKS_REFRESH_COOLDOWN_SECONDS:
            return  # still cooled: keep serving the cached keys
        _jwks_refresh_attempt_at = now
        _jwks_cache = {}


def _reset_jwks_refresh_cooldown_for_tests() -> None:
    """Tests only: the cooldown would make consecutive rotation tests
    sleep 5 minutes otherwise."""
    global _jwks_refresh_attempt_at
    with _jwks_lock:
        _jwks_refresh_attempt_at = 0.0


def _key_for_kid(token: str) -> tuple:
    """Return (verification_key, algorithm) for the token's kid.

    Refreshes the JWKS (cooldown-bounded) when a token carries an
    unknown kid — the key-rotation moment — before giving up.
    """
    header = pyjwt.get_unverified_header(token)
    kid = header.get("kid")
    alg = header.get("alg")
    keys = fetch_jwks().get("keys", [])
    for k in keys:
        if kid is None or k.get("kid") == kid:
            return k, alg or k.get("alg", "ES256")
    _invalidate_jwks_cache()
    keys = fetch_jwks().get("keys", [])
    for k in keys:
        if kid is None or k.get("kid") == kid:
            return k, alg or k.get("alg", "ES256")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def verify_supabase_token(token: str) -> dict:
    """Verify a Supabase access token; return its claims.

    Fail-closed: signature (JWKS), issuer, audience and expiry must all
    check out, and the token must be a REAL user session — anonymous
    sign-in tokens (is_anonymous) are rejected even though anonymous
    sign-in is off today: it is one dashboard toggle away from minting
    budgeted accounts otherwise (review finding 2026-09-08).

    Failure split: bad token → 401 (frontend signs the session out);
    the JWKS fetch itself failing → 503 (auth temporarily unavailable —
    a Supabase blip must not mass-sign-out every active user through
    the frontend's 401 interceptor).
    """
    try:
        key, alg = _key_for_kid(token)
        public_key = pyjwt.algorithms.RSAAlgorithm if alg.startswith("RS") else pyjwt.algorithms.ECAlgorithm
        pem = public_key.from_jwk(key)
        claims = pyjwt.decode(
            token,
            key=pem,
            algorithms=[alg],
            audience=AUDIENCE,
            issuer=ISSUER,
            leeway=CLOCK_SKEW_SECONDS,
        )
    except HTTPException:
        raise
    except httpx.HTTPError as exc:  # transport/HTTP failure reaching the JWKS
        logger.warning("JWKS fetch failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is temporarily unavailable — try again shortly",
        ) from exc
    except Exception as exc:  # PyJWTError, KeyError, ValueError — all 401
        logger.info("Rejected auth token: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    if claims.get("is_anonymous"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    role = claims.get("role")
    if role is not None and role != AUDIENCE:
        # role is absent on some token shapes; when present it must be
        # the authenticated audience, not anon/service roles.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return claims


def get_authenticated_user(
    request: Request, db: Session = Depends(get_db)
) -> User:
    """Every business route starts here — the caller's account.

    Bearer token → Supabase claims → mirror row. A person WITH a mirror
    row never touches the launch gate: their request answers from the
    row alone (the RLS-scoped request session sees exactly that row).
    First sight is the gate's one door: SIGNUP_CAP seats, the
    signup_waitlist queue behind them, and the mirror-row creation all
    live in app.services.signup_gate — on the SERVICE session, because
    counting other people's rows and inserting into users are both
    things the request session must not (and on Postgres cannot) do.
    """
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    claims = verify_supabase_token(auth.removeprefix("Bearer ").strip())

    try:
        user_id = uuid.UUID(str(claims.get("sub", "")))
    except (ValueError, AttributeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    # MIG-WO3 review (2026-09-09): the RLS identity rides the SESSION
    # object (session.info['rls_sub']) — set HERE, from the VERIFIED
    # claims, the only setter. It must not be a contextvar: FastAPI runs
    # each sync dependency in its own threadpool context copy, so a set
    # in this dependency would not reliably reach get_db's session.
    # Whatever the dependency verified is exactly what the policies see.
    db.info["rls_sub"] = user_id

    user = db.get(User, user_id)
    if user is None:
        # First sight: the launch gate. Admitted → the service session
        # commits the mirror row + Profile and fires the drip, and the
        # re-fetch below picks the row up (READ COMMITTED on Postgres,
        # statement-scoped reads on SQLite). Refused → WaitlistedError
        # (403) or 401 (tombstoned waitlist row / duplicate email)
        # propagates from the gate.
        from app.core.database import SessionLocal
        from app.services import signup_gate

        svc = SessionLocal()
        try:
            signup_gate.first_signin(
                svc,
                user_id,
                str(claims.get("email") or f"{user_id}@unknown.invalid"),
                request,
            )
        finally:
            svc.close()
        user = db.get(User, user_id)
        if user is None:
            # Cannot happen for an admitted person (the gate committed
            # the row before returning); the honest answer if it ever
            # does is the same 401 the race-loser-with-no-row gets.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token",
                headers={"WWW-Authenticate": "Bearer"},
            )
    if not user.is_active:
        # Tombstone (GDPR erasure): the account is dead. Supabase's
        # access tokens stay signature-valid up to ~1h after the
        # identity is deleted — the tombstone is what turns that window
        # into 401s instead of resurrected mirror rows.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


class WaitingPerson:
    """A waitlisted caller — a verified Supabase identity with NO users
    row. Every route refuses them (the waitlisted 403 from the gate);
    DELETE /api/v1/account/delete is the single exception, and this is
    what it receives instead of a User."""

    def __init__(self, uid: uuid.UUID) -> None:
        self.id = uid


def get_authenticated_user_or_waiting(
    request: Request, db: Session = Depends(get_db)
):
    """account/delete's gate: exactly get_authenticated_user, plus the
    one exception — a person waiting in the queue may erase themselves
    (their Supabase identity is real data even without a seat)."""
    from app.services.signup_gate import WaitlistedError

    try:
        return get_authenticated_user(request, db)
    except WaitlistedError as exc:
        return WaitingPerson(exc.uid)


def _ensure_profile(user: User, db: Session) -> None:
    """Retained for callers outside the sign-in path (none today — the
    gate owns first sight). Same contract as before: the Profile row,
    inside the caller's savepoint."""
    from app.models import Profile as ProfileModel

    if not db.query(ProfileModel).filter(ProfileModel.user_id == user.id).first():
        db.add(ProfileModel(user_id=user.id, is_active=1))


# current_active_user is imported across the API layer (deps.py); keep
# the name as an alias so the swap is one import, not twelve.
current_active_user = get_authenticated_user


# Optional dependency retained for any future "maybe-authenticated"
# route; returns None instead of 401/403.
def get_optional_user(
    request: Request, db: Session = Depends(get_db)
) -> Optional[User]:
    if not request.headers.get("authorization", "").startswith("Bearer "):
        return None
    from app.services.signup_gate import WaitlistedError

    try:
        return get_authenticated_user(request, db)
    except (HTTPException, WaitlistedError):
        return None
