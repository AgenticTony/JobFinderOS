"""
Configuration settings for JobFinderOS.
Loads from environment variables using pydantic-settings.

Reuses the TalentHive AI setup: same GLM_API_KEY and Z.ai endpoint,
so an existing TalentHive key works unchanged.
"""

from functools import lru_cache
from typing import List

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Application
    APP_NAME: str = "JobFinderOS"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"

    # Database — SQLite by default for zero-config local use.
    # Set DATABASE_URL to a PostgreSQL URL for production.
    DATABASE_URL: str = "sqlite:///./jobfinderos.db"

    # AI — same Z.ai endpoint as TalentHive, model tuned for speed.
    # glm-4.6 + thinking disabled: ~5s per match vs 75-90s with reasoning on.
    # Set GLM_THINKING=enabled for deeper (much slower) reasoning.
    GLM_API_KEY: str = ""
    GLM_BASE_URL: str = "https://api.z.ai/api/coding/paas/v4"
    # Mistral — the EU-resident inference path (MIGRATION.md MIG-WO5).
    # Mistral's OWN models were rejected for matching (they keep nearly
    # everything: mistral-large scored 45-58 on jobs glm-5.1 scored 18-22).
    # This config is NOT for those models — it is pre-positioned for routing
    # GLM through Mistral's EU regional endpoint, which is verified non-proxy
    # (Z.ai is absent from Mistral's sub-processor list) but currently
    # tier-gated. Set MISTRAL_BASE_URL to https://api.eu.mistral.ai/v1 when
    # that unlocks — the default global endpoint is NOT region-pinned.
    #
    # Declared here because Settings forbids extra inputs: an undeclared key
    # in .env stops the app importing at ALL — the running process survives
    # on its old config while every new process (launchd restart, pytest,
    # scripts, deploy) fails.
    MISTRAL_API_KEY: str = ""
    MISTRAL_BASE_URL: str = "https://api.mistral.ai/v1"
    GLM_MODEL: str = "glm-5.1"
    GLM_THINKING: str = "disabled"  # disabled | enabled

    # Email applications (Resend — same provider TalentHive used)
    RESEND_API_KEY: str = ""
    APPLY_FROM_EMAIL: str = ""
    # Beta feedback notifications land here (feedback_service.notify_owner);
    # reply-to is set to the submitter's account email for one-click follow-up.
    FEEDBACK_NOTIFY_EMAIL: str = "anthony@flutterhive.dev"

    # Matching
    # Safety ceiling on AI EVALUATIONS per run — a spend guard, never a
    # throughput limit. Candidates are selected newest-first through a
    # much larger window (MATCH_CANDIDATE_WINDOW) and cheap-gated
    # (language, dedupe, exclude keywords, no-description) BEFORE this
    # cap applies, so no plausible ad is starved. History: shipped at 25
    # as a raw SQL LIMIT placed before the gates — plausible ads aged
    # out unevaluated (the dream-job starvation bug).
    MAX_JOBS_PER_MATCH_RUN: int = 200
    # WO-14 D1: a manual Hunt inside this window skips the SCRAPE (board
    # quota is what repeat presses cost — a job is scored once per user
    # ever, so matching is already free). Matching still runs; the notice
    # tells the user when the last real scrape happened. Onboarding
    # backfill bypasses it (new scope keys need their deep fetch). The
    # scheduled cron path never goes through run_pipeline, so the server
    # hunts are unaffected.
    HUNT_SCRAPE_COOLDOWN_MINUTES: int = 45
    # WO-14 D3 (trial gating v1 — count cap): AI EVALUATIONS per user per
    # UTC day, enforced inside run_matching so manual AND scheduled hunts
    # both inherit it (the 7-day × 10/day = 70-job trial economics count
    # cron runs). Display is never capped — the money is spent before
    # anything renders. Applies to ALL users while no plans exist (WO-16
    # lands tiers); v2 replaces the count with a spend budget (WO-05's
    # per-call cost table now exists — see ai_usage).
    TRIAL_DAILY_SCORE_CAP: int = 10
    # WO-14 D2: day 1 carries ~2.5× the daily allowance so the first
    # session proves the product; the backlog then drips freshest-first
    # over following days ("new matches every morning").
    TRIAL_DAY1_SCORE_CAP: int = 25
    # Beta (owner decision 2026-09-04): hunts run UNCAPPED. The
    # WO-14 trial caps and the matching time budget exist for the
    # paid-tier economics that don't exist yet — during beta a
    # hunt drains the user's whole in-scope backlog in one run
    # ("137 jobs come in, all 137 get assessed"). Flip to False
    # when WO-16 lands tiers.
    BETA_UNCAPPED_HUNTS: bool = True
    # Never-evaluated candidates loaded per run (newest first) for cheap
    # pre-filtering before AI evaluation.
    MATCH_CANDIDATE_WINDOW: int = 500
    # WO-02: emergency cost lever — 'off' skips the per-draft
    # fabrication judge (Layer A still guards). Default: on.
    FABRICATION_JUDGE: str = "on"
    # WO-05: empty = telemetry off (no-op init)
    SENTRY_DSN: str = ""
    ENVIRONMENT: str = "development"  # glm-4.6 no-thinking: ~5-10s per job
    MATCH_KEEP_MIN_SCORE: int = 25  # below this a match never enters the queue
    # Dead-band floor. Scores in [DEADBAND, KEEP_MIN) are re-scored once and
    # AVERAGED before the keep/dismiss call. 50 pooled samples put real noise
    # at SD 5.5, ±11 at 95% — the band must cover that below the keep line,
    # so DEADBAND = KEEP_MIN − 2×SD = 25 − 12 = 13. Below the floor a job
    # is confidently bad and never pays for a second AI call. (Averaging,
    # not "leave as new": re-queuing would re-score the same borderline
    # jobs on every run forever, unbounded.)
    MATCH_DEADBAND_MIN_SCORE: int = 13
    MATCH_STALE_DAYS: int = 30  # pending matches older than this are auto-passed
    MAX_POSTING_AGE_DAYS: int = 30  # postings older than this are never stored
    MATCH_TIME_BUDGET_SECONDS: int = 420  # hard stop; frontend pipeline timeout is 600s
    # Fan-out width for the per-job AI scoring in the matching loop
    # (2026-09-09): the loop was serial — one ~6s GLM call at a time,
    # dead-band re-samples inside the same iteration — and the hunt's
    # lock TTL literally encodes users × 7min. GLM calls are I/O-wait,
    # so the worker's 0.5 CPU is not the limit; the serial await is.
    # 8 is the default; the flat-rate key's behaviour under parallelism
    # is UNMEASURED — watch latency/errors on the first uncapped hunts
    # and tune here, not in code.
    MATCH_CONCURRENCY: int = 8
    # Process-wide cap on in-flight GLM calls, ACROSS hunts and users
    # (2026-10-16 beta day: three first hunts × MATCH_CONCURRENCY=8 on
    # one flat-rate key → a 429 and two malformed replies on user-waiting
    # tailors). Background matching may use at most
    # AI_MAX_CONCURRENCY - AI_INTERACTIVE_RESERVE slots; interactive calls
    # (tailor, judge, extract, suggest) may use all of them and jump the
    # queue. Per PROCESS: the hunt cron is a separate service with its
    # own gate.
    # Output cap for TAILOR calls only (owner decision 2026-10-16): the
    # package is the whole rewritten CV + cover letter + changes summary
    # in one JSON; the shared 2000 cap (sized for match JSON) cut long
    # CVs at ~8.5k chars every time. A ceiling, not spend.
    # Match/judge/suggest keep GLM's base cap (2000).
    TAILOR_MAX_TOKENS: int = 20000
    # Extract returns a whole structured profile (roles, skills, summary);
    # 2000 cut long CVs' JSON on every attempt. Owner decision 2026-11-11:
    # raise it. A ceiling, not spend.
    EXTRACT_MAX_TOKENS: int = 8000
    AI_MAX_CONCURRENCY: int = 8
    AI_INTERACTIVE_RESERVE: int = 2
    # WO-31: the durable ai_jobs queue. Which process drains it:
    #   api    — a thread inside the API (beta: $0 extra, always-on #130)
    #   worker — a dedicated worker process (launch; the API only enqueues)
    #   inline — the enqueuing request drains synchronously (tests/local)
    #   off    — nobody drains (tests drive drain_once() themselves)
    AI_DRAINER: str = "api"
    # AIMD inside the drainer: start here, +1 per clean 60s, halve on 429.
    AI_CONCURRENCY_START: int = 4
    AI_CONCURRENCY_MAX: int = 8
    # A claimed job's lease; renewed every AI_JOB_HEARTBEAT_SECONDS while
    # the call runs. An expired lease (crash/deploy) re-queues the job.
    AI_JOB_LEASE_SECONDS: int = 240
    AI_JOB_HEARTBEAT_SECONDS: int = 30
    COMPOSIO_API_KEY: str = ""  # integrations layer (Settings page)
    # Beta (owner decision 2026-09-01): email applications ship from the
    # USER'S OWN connected Gmail, not a platform sender. The interim
    # Resend path is OFF (applications carried the platform address).
    # Composio's Gmail actions can't attach our PDFs (s3key-only), so
    # sending stays off until the first-party Google OAuth build lands
    # post-beta. Browser and manual apply remain available throughout.
    EMAIL_APPLY_ENABLED: bool = False

    # Beta onboarding drip (2026-09-03): on register, best-effort create
    # the Resend contact + fire user.created — the Resend automation
    # listening for that event runs the daily "how to use this section"
    # series. Off until the automation copy is reviewed and enabled in
    # the Resend dashboard; both must flip together.
    ONBOARDING_EMAILS_ENABLED: bool = False
    # Spare Cloudflare R2 credentials (owner-provided 2026-09-01, in
    # backend/.env). DECLARED ONLY so the strict Settings gate accepts
    # them — the live off-site backup target is the B2 rclone remote
    # (ops/com.jobfinderos.backup.plist); nothing reads these yet.
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_ENDPOINT: str = ""

    # Auth (MIG-WO2): Supabase Auth owns identities — this API verifies
    # its asymmetrically-signed JWTs against the project's JWKS
    # (app/users.py). No shared secret lives here anymore; the deleted
    # fastapi-users settings (AUTH_SECRET, AUTH_TOKEN_LIFETIME_SECONDS,
    # the per-IP auth throttles, TRUST_PROXY_HEADERS) retired with it.
    # Token lifetime/revocation are Supabase session properties (password
    # change terminates sessions — doc-verified 2026-09-08).

    # CV storage backend: "local" (disk) or "supabase" (official REST, docs:
    # supabase.com/docs/guides/storage/uploads). Vercel Blob was rejected:
    # no officially documented REST API.
    STORAGE_BACKEND: str = "local"
    SUPABASE_URL: str = ""
    SUPABASE_SERVICE_KEY: str = ""
    SUPABASE_STORAGE_BUCKET: str = "cvs"

    # Launch gate (docs/marketing/launch-plan.md §0.3): the hard signup
    # cap. A seat is a users row with is_active true; a person seen for
    # the first time is admitted only while active seats + everyone still
    # waiting (signup_waitlist) < cap, otherwise they join the queue and
    # every signed-in route answers the waitlisted 403. Optional integer
    # >= 0 (negative refuses to start); UNSET means the mode's default —
    # 50 in production (DEBUG=false, render.yaml), no cap in development
    # so existing local/test flows stay exactly as they were. 0 is a real
    # cap of zero seats, never 'no cap'.
    SIGNUP_CAP: int | None = None

    # Scraping
    SCRAPE_SOURCES: str = "arbeitnow,remotive,jobicy,workingnomads,jobtech"
    SCRAPE_TIMEOUT_SECONDS: int = 20

    # Sweden — JobTech / Platsbanken (Arbetsförmedlingen's open API).
    # Keyless works for light use; get a free key at jobtechdev.se for production.
    # Queries are PER-USER and derived from their CV during onboarding — a nurse
    # gets "undersköterska, vårdcentral", a developer gets "utvecklare". This
    # global default only applies before onboarding has run; empty = wait for
    # onboarding rather than scrape the wrong profession's jobs.
    JOBTECH_API_KEY: str = ""
    JOBTECH_QUERIES: str = ""


    # UK — Reed.co.uk jobs-search API (key = basic-auth username, empty password).
    # Keywords/location become per-user at onboarding; these are manual overrides.
    # Empty keywords + a location = ALL professions in that area (neutral default).
    REED_API_KEY: str = ""
    REED_KEYWORDS: str = ""
    REED_LOCATION: str = ""
    REED_DISTANCE_MILES: int = 20

    # UK — Adzuna jobs API (free keys at developer.adzuna.com)
    ADZUNA_APP_ID: str = ""
    ADZUNA_APP_KEY: str = ""

    # SE + GB — Careerjet aggregator (basic-auth API key; serves both countries
    # via locale codes sv_SE / en_GB). The Referer must match the website
    # declared in the Careerjet partner portal, and user_ip must be declared
    # there too.
    CAREERJET_API_KEY: str = ""
    CAREERJET_REFERER: str = "https://github.com/AgenticTony"
    # Static-IP egress for Careerjet (2026-09-11). The partner portal's IP
    # allowlist caps at 8 ADDRESSES (a /24 counts as 256), so Render's shared
    # outbound ranges can never be declared. Production routes EVERY
    # Careerjet request — the search, the location retry, and the public-IP
    # lookup that fills user_ip — through a static-IP HTTP proxy whose
    # addresses ARE declared. Empty = direct egress (local dev).
    CAREERJET_PROXY_URL: str = ""

    ENABLE_SCHEDULER: bool = False
    SCRAPE_INTERVAL_MINUTES: int = 60
    # PIPE-18: hunt claim TTL override, minutes. Empty (default) = the
    # worker COMPUTES it from the worst case (scrape allowance + one
    # matching budget per onboarded user, floored at 45). Set only as an
    # ops escape hatch — a value smaller than a real hunt cycle invites
    # TTL-steal overlap.
    HUNT_CLAIM_TTL_MINUTES: int | None = None
    # The EXTERNAL cron's hunt times (UTC, comma list "HH:MM") — set when
    # hunts run via the render.yaml cron job instead of the dev scheduler.
    # /api/v1/pipeline/status uses it to report an honest next-run time;
    # empty = cadence unknown (dashboard shows "manual hunts only").
    HUNT_TIMES_UTC: str = ""
    # WO-25: on Render, only builds from this branch may apply pending
    # migrations at boot (RENDER_GIT_BRANCH is compared against it). A
    # build from any other branch with pending revisions refuses to boot.
    MIGRATION_BRANCH: str = "main"

    # CORS
    # Explicit origins ONLY. With allow_credentials=True a wildcard origin is
    # reflected verbatim by Starlette, letting any website read the API from
    # the user's browser (CV/PII exfil). Production sets its real origin.
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    def get_cors_origins(self) -> List[str]:
        """Parse CORS origins from comma-separated string."""
        if self.CORS_ORIGINS == "*":
            return ["*"]
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    def get_scrape_sources(self) -> List[str]:
        """Parse enabled scrape sources from comma-separated string."""
        return [s.strip().lower() for s in self.SCRAPE_SOURCES.split(",") if s.strip()]

    def signup_cap(self) -> int | None:
        """The effective signup cap, or None when there is none.

        An explicit SIGNUP_CAP is taken literally (0 included — a real
        cap of zero seats). Unset falls back to the launch-plan default:
        50 seats in production, uncapped in development/tests, so the
        existing DEBUG=true flows need no change."""
        if self.SIGNUP_CAP is not None:
            return self.SIGNUP_CAP
        return None if self.DEBUG else 50

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)

    @model_validator(mode="after")
    def _production_guards(self) -> "Settings":
        """Fail fast on insecure production config (never auth against a
        missing identity provider; never reflect-echo CORS by accident).
        Both the API and the worker run this at import — BEFORE anything
        binds a port or claims a lock — so every guard here is
        process-wide. (MIG-WO2: the old AUTH_SECRET strength guard died
        with fastapi-users; SUPABASE_URL replaces it — without it no
        request could ever authenticate.)"""
        import logging

        # Launch gate: a negative SIGNUP_CAP is nonsense in every mode
        # (it would mean "refuse everyone including existing seats'
        # revalidation arithmetic"), so both the API and the worker
        # refuse to start on it — same fail-fast class as the guards
        # below, but not DEBUG-gated.
        if self.SIGNUP_CAP is not None and self.SIGNUP_CAP < 0:
            raise ValueError(
                f"SIGNUP_CAP must be an integer >= 0 (got {self.SIGNUP_CAP}) — "
                "0 is a real cap of zero seats; unset means the mode's "
                "default (50 in production, no cap in development)"
            )
        if not self.DEBUG:
            if not self.SUPABASE_URL:
                raise ValueError(
                    "SUPABASE_URL must be set when DEBUG=false — auth "
                    "verifies Supabase JWTs against "
                    "{SUPABASE_URL}/auth/v1/.well-known/jwks.json; an "
                    "unset URL means no request can ever authenticate"
                )
            # r5: the cron's empty-DATABASE_URL incident, API variant —
            # WORSE. An unset/SQLite URL boots fine, /health answers
            # SELECT 1 with 200, the deploy goes healthy, and signups land
            # in an EPHEMERAL container file (gone on the next deploy). A
            # missing sync:false secret after service recreation produces
            # exactly this shape; refuse it at import in BOTH processes.
            if not self.DATABASE_URL.startswith("postgres"):
                raise ValueError(
                    "DATABASE_URL must be Postgres when DEBUG=false (got "
                    f"{self.DATABASE_URL!r}) — an unset URL silently "
                    "defaults to SQLite and accepts traffic into an "
                    "ephemeral file. This is the recreated-service/"
                    "missing-secret failure mode: fail at boot, not after "
                    "users sign up."
                )
            # OPS-7: the same recreation incident, storage variant. The
            # blueprint syncs STORAGE_BACKEND=supabase as a LITERAL (it
            # survives service recreation) while SUPABASE_* are sync:false
            # secrets (they do NOT — the runbook's documented incident).
            # Without this guard the app boots green and every CV
            # upload/delete 500s at runtime, the first time
            # SupabaseStorage needs the key. Keyed on the SELECTED backend,
            # not on production itself: local storage stays a legitimate
            # shape (storage.py: dev and single-user deploys on a real
            # disk), so DEBUG=false + STORAGE_BACKEND=local must not be
            # refused here.
            if self.STORAGE_BACKEND == "supabase" and (
                not self.SUPABASE_URL or not self.SUPABASE_SERVICE_KEY
            ):
                missing = ", ".join(
                    name
                    for name, value in (
                        ("SUPABASE_URL", self.SUPABASE_URL),
                        ("SUPABASE_SERVICE_KEY", self.SUPABASE_SERVICE_KEY),
                    )
                    if not value
                )
                raise ValueError(
                    "STORAGE_BACKEND=supabase requires SUPABASE_URL and "
                    f"SUPABASE_SERVICE_KEY to be set (missing: {missing}) "
                    "— a missing sync:false secret after service "
                    "recreation produces exactly this shape. Fail at "
                    "boot, not on the first CV upload."
                )
            if "*" in self.get_cors_origins():
                raise ValueError("CORS_ORIGINS=* is not allowed when DEBUG=false")
            # r4: an EMPTY prompt deploys fine and serves an app no origin
            # can call ("".split(",") == [""]); a scheme-less entry does
            # the same per-origin. Refuse both at boot, not in the browser.
            origins = self.get_cors_origins()
            if not origins or any(
                    not o or not o.startswith(("http://", "https://"))
                    for o in origins):
                raise ValueError(
                    "CORS_ORIGINS must be a non-empty list of http(s):// "
                    "origins when DEBUG=false (got "
                    f"{self.CORS_ORIGINS!r}) — e.g. "
                    "https://jobfinderos.pages.dev"
                )
        else:
            logging.getLogger(__name__).warning(
                "DEBUG=true — development mode (relaxed auth/CORS guards)"
            )
        return self


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


# Global settings instance
settings = get_settings()
