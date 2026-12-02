# JobFinderOS — Project Memory

> Auto-loaded context for AI coding sessions. Keep this current as the project evolves.
> Last updated: 2026-08-30

## MANDATORY DEVELOPMENT STANDARDS — read before every task

These are binding rules learned from review passes where bugs shipped that
should have been caught at build time. They are NOT optional.

### 1. Adversarial self-review before every commit
After writing code, re-read the diff looking for what you got wrong:
- **Grep for the old pattern surviving** — if you refactored X to Y,
  `grep -rn "old_pattern"` must return zero relevant hits. Verify, don't trust intent.
- **Verify function boundaries by inspection** — when moving code between
  functions, read the actual function spans (line numbers) to confirm the
  change landed where intended. The temperature=0.0 bug was a change placed
  in `tailor_application` while the comment said `match_job`.
- **Check that every claim in the commit message is true in the code** —
  if the commit says "all call sites scoped", grep to prove it.

### 2. Write the test that would catch the bug BEFORE writing the fix
If you can't describe how the bug would manifest, you don't understand it.
- Assert on the **outbound artifact** (what reaches the outside world),
  not just the row state. The TestOutboundIdentity pattern: two users,
  assert the AI prompt receives the right CV text, the email payload carries
  only the sender's name, Bob's name never appears in Alice's subject.
- **Prove the test catches the bug**: temporarily revert the fix, confirm
  the test fails with a message naming the blast radius, then restore.
  A green test that has never been seen red is not evidence.

### 3. When you say "every X is Y", grep to prove it
A claim about the codebase is a fact claim. Verify by execution:
```
grep -rn "get_active_profile(db)" app/ | grep -v "user_id="
grep -rn "temperature=" app/services/ai_service.py
grep -rn "time.sleep" app/services/scrapers/
```
Do this BEFORE the commit, not after the reviewer finds it.

### 4. Testing is part of building, not an afterthought
Every feature ships WITH its tests in the same commit. The test suite
grows with the codebase. No "I'll add tests later" — that's how the
temperature bug survived three review passes.

### 5. Green CI does not mean correct
CI proves the code runs, not that it's right. The reviewer's method:
prove it's broken → fix it → prove the fix works → prove the test
would catch a regression. That's the standard.

### 6. Function-span verification for any code-moving change
When moving, copying, or parameterizing code between functions:
```python
src = open(file).read()
fn_a = src.index("def function_a")
fn_b = src.index("def function_b")
calls_in_a = re.findall(r"self\._method\([^)]*\)", src[fn_a:fn_b])
# VERIFY the change is in the right function
```
Never trust line numbers from a previous grep — the file may have changed.

### 7. Concurrent sessions on this repo will collide
If another session is working on this repo, changes will be swept up or
reverted accidentally. Serialize sessions or use separate branches. The
`git checkout -- .` command is particularly dangerous — it reverts ALL
uncommitted work, not just yours.

### 8. The test database must NEVER be the live database
`tests/conftest.py` owns `DATABASE_URL` before any app import. Never
override it from a test module. Never remove the conftest guard. The
drop_all() in test fixtures will destroy production data if the binding
drifts. This happened once (recovered from backup); the conftest makes
it structurally impossible now.

### 9. End of session: sync the brain
After committing, run the 3-command checklist in
"End-of-session brain sync" near the bottom of this file (`gbrain sync`,
`gbrain import docs`, re-capture edited root/config files). The brain is
a snapshot — it only knows what has been synced.

### 10. Production cases never enter the repo verbatim — the repo is PUBLIC
Bugs found on real user data (drafts, CVs, job matches) become tests, but
the fixture must be **invented**, not copied: rewrite every fact that came
from a user (team sizes, countries, employers, tools, phrasing) while
keeping the *shape* that triggers the bug. No names, emails, user/draft
IDs, CV sentences or AI output from production in code, tests, comments,
commit messages, PR bodies or work orders — aggregate numbers (counts,
tokens, costs) are fine. Then prove the invented fixture still goes red
against the pre-fix code (an anonymised test that no longer reproduces
the bug is worthless). Learned 2026-10-16: PR #133's fixture copied a
beta tester's CV lines into the public repo and was merged before the
outward sweep caught it.

## What this is

**JobFinderOS** — an operating system for job hunting. The job-seeker inversion of
[TalentHive](https://github.com/AgenticTony/TalentHiv) (Anthony's recruiter-side AI screening
tool, cloned read-only at `~/Desktop/talenthive/` — outside this repo since 2026-10-13). One CV on file → many scraped jobs → AI match →
approve → AI-tailored CV & cover letter → review → send.

**Owner:** Anthony Foran (GitHub: AgenticTony). Solo project, personal use, two-country
scope (Sweden + UK) for multi-user testing later.

**Full TalentHive reference index:** `docs/TALENTHIVE_INDEX.md` (file-by-file map of the
foundation, including how the GLM screening engine works).

**This repo's own full index:** `docs/PROJECT_INDEX.md` (file-by-file map of backend /
frontend / ops / docs, verified stats, and a findings ledger; indexed 2026-08-30).

## Stack & run commands

- **Backend:** FastAPI + SQLAlchemy 2 + SQLite→Postgres (`backend/jobfinderos.db`), Python 3.12, pydantic v2
  - Run: `cd backend && .venv/bin/uvicorn app.main:app --port 8000` (under launchd agent)
  - API docs: http://localhost:8000/docs
  - Docker: `docker build -t jobfinderos-backend backend/`
- **Frontend:** Next.js 16 + React 19 + Tailwind 4 + Zustand, Node 24
  - Run: `cd frontend && npm run dev` → http://localhost:3000
  - Type-check: `npx tsc --noEmit --noUnusedLocals --noUnusedParameters`
- **Tests:** `cd backend && PYTHONPATH=. .venv/bin/python -m pytest tests/ -q`
  - All 437 tests must be green before any commit
  - Flow test: `PYTHONPATH=. .venv/bin/python tests/test_flow.py`
  - Calibration (opt-in, costs API calls): `RUN_CALIBRATION=1 pytest tests/test_calibration.py`

## Pipeline (implemented & verified)

```
scrape (8 sources) → dedupe → per-user gates (location/language/freshness) → store
  → AI match vs CV (score/tier/skills, glm-5.1, anchored rubric, temp=0)
  → user approves match in UI
  → AI tailors CV + cover letter for THAT job (ApplicationDraft, user edits)
  → user approves draft → send: email w/ 3 PDFs (Resend) or browser/manual
```

Match-time dedupe (WO-18): beyond the exact key, `likely_same_job` collapses
copies whose location field is missing (employer link carries the pair) or
conflicting (ad-text shingle identity only — the two-offices rule), and every
collapse's survivor is picked by `collapse_preference` (live apply link >
source rank official-over-aggregator > direct employer > fuller text). Decided
matches are never re-opened; undecided ones flip for a strictly better copy.

## KEY INVARIANTS — never break these

1. **The original CV is immutable.** Written once at upload, read-only forever.
   Every job-specific version lives in its own `ApplicationDraft` row.
2. **All AI output talks TO the job seeker** ("Your tech stack…"), never "the candidate".
3. **Nothing is sent without explicit user approval** — approve match → review draft → send.
4. **Zero unconfirmed fabrication in tailoring** (WO-23 wording) — every
   fact must trace to the original CV, the profile's vouched facts, or a
   per-draft attestation. No claim ships that the user hasn't written or
   confirmed; the AI inventing on their behalf still blocks.
5. **Profession-agnostic platform** — queries/titles derive from each user's CV via onboarding.
6. **Per-user data isolation** — every profile/match/draft/application lookup is scoped
   by user_id. The unsafe unscoped call is inexpressible (required keyword-only params).
7. **Job postings are a shared pool** — user.status mutations NEVER write to job_postings.
   Per-user state lives in match_results (decision, dismissed_reason) and applications.
8. **Outbound content must carry the sender's identity** — test on the artifact
   (AI prompt input, email payload, PDF attachments), not just the row ownership.

## AI setup (GLM via Z.ai)

- **Model: `glm-5.1`** (switched from glm-4.6 which had 24-point run-to-run variance)
- Matching: temperature=0.0, anchored rubric in prompt, ~6s/call, fanned out
  MATCH_CONCURRENCY-wide (default 8) on a bounded pool — AI calls on pool
  threads inside copied contexts (ai_usage attribution survives), every DB
  write on the calling thread. First measured under load 2026-10-16
  (3 concurrent first hunts → a 429 + 2 malformed replies on user-waiting
  tailors). Since then every GLM call passes a process-wide gate
  (`AICallGate`: AI_MAX_CONCURRENCY=8, AI_INTERACTIVE_RESERVE=2 —
  background matching gets ≤6 slots, interactive calls jump the queue);
  interactive kinds (tailor/judge/extract/suggest) retry 429 with
  bounded backoff honouring Retry-After, then fail with `AIBusyError`;
  match calls never retry. 429s now leave a zero-token ai_usage row
  (detail `rate_limited (429)`). Per process: the hunt cron has its own gate.
  Same day, reproduced with NO load: 2 of the 3 failures were deterministic
  — raw newlines inside JSON strings (`_parse_json` now uses
  `strict=False`) and long-CV packages cut at the shared 2000-token cap
  (tailor calls now pass `settings.TAILOR_MAX_TOKENS=20000`, owner
  decision; extract passes `settings.EXTRACT_MAX_TOKENS=8000`, owner
  decision 2026-11-11; match/judge/suggest stay at 2000). A
  `finish_reason=length` reply fails on the first attempt instead of
  three identical re-asks.
- **WO-31 A1 (2026-10-16): interactive AI work is a durable queue.**
  Tailor (Prepare / Try again), recheck (Check again + attest's final
  check), CV extract (upload) and suggest-queries enqueue an `ai_jobs`
  row and return 202 with `queue`/`extraction`/`job` state (position,
  ETA, paused_until); ONE drainer (`app/services/ai_queue.py`,
  `AI_DRAINER=api` — a thread in the API) makes the calls. Provider load
  (429 / timeout / 5xx / quota) re-queues with `next_attempt_at`
  (Retry-After honoured, no attempt ceiling) — it never fails a user's
  request; `failed` is for non-load causes only, each with an action.
  Leases + lease-token CAS = exactly-once result (at-least-once call).
  Partial unique (kind, user, subject) = idempotency. The suite runs
  `AI_DRAINER=inline` (conftest); queue tests drive `drain_once()`.
  Hunt matching is NOT on the queue yet (WO-31 step 3).
- Tailoring: default temperature 0.3 (variety in cover letters is desirable).
  Craft rules adopted 2026-09-15 from the cv-writing.skill tier-1 review
  (posting-aligned emphasis, voice preservation / anti-AI-tell register,
  cover-letter structure, Swedish register), same-day review-hardened (t2)
  so every rule stays traceable by the fabrication guard — the guard's truth
  is CV + profile and it NEVER sees the job posting, so rules must not push
  the model toward posting-only terms, quoted team names, or non-CV
  practicalities. Measured before/after per WO-02 discipline; rate pairs and
  residual classes in the WO-02 addendum. The tailor prompt is versioned:
  `AIService.tailoring_prompt_version()` = `t4-92da8e21` (input-composition v4: the WO-19 A trust blocks; t4 = WO-19 D removed the copied-backslash sentence), pinned in
  `TestTailorPromptCraft` — silent edits fail CI like the match prompt.
- Prompt version: `AIService.matching_prompt_version()` — SHA-256 of the prompt
  text; any accidental edit changes the version and calibration tests fail
- Dead-band: scores in [13, 25) are re-scored once and averaged before keep/dismiss
- 241 of 243 match rows carry `m2-62c2452b`; only 2 remain `legacy-unversioned`
  (verified 2026-08-31). The bulk re-score is done.

## Job sources

| Source | Countries | Auth | Notes |
|---|---|---|---|
| jobtech (Platsbanken) | SE | none (key optional) | Government open data, effectively uncapped |
| reed | GB | basic-auth key | 2,000 req/hr — effectively unlimited |
| careerjet | SE+GB | key + declared IP (max 8 addresses) + Referer | 1,000 req/hr. Prod egress via `CAREERJET_PROXY_URL` (static-IP proxy) — Render's shared /24s can't be declared |
| adzuna | (none — module retained) | app_id + key | Demoted from the GB pack (WO-08: Reed carries the UK). Retained for the US/AU expansion backbone |
| arbeitnow, remotive, jobicy, workingnomads | shared | none | Public feeds |

## Multi-user architecture (Phase 1b, COMPLETE; auth = Supabase since MIG-WO2)

- **Auth on every route**: MIG-WO2 (2026-09-08) — Supabase Auth owns
  identities; the API verifies ES256 access tokens against the project JWKS
  (`app/users.py`; algorithm read from the key — the live project is ES256,
  NOT RS256) and mirror-upserts the users row on first sight (that first
  request also creates the Profile row + fires the onboarding drip).
  Signup/login/forgot/reset are hosted Supabase flows (frontend:
  `@supabase/supabase-js`, PKCE, `/login` + `/reset-password`).
  fastapi-users, the async auth engine, AUTH_SECRET and the auth rate-limit
  buckets are DELETED; password policy + auth throttling are Supabase's.
  Session revocation on password change is Supabase-native (the P1-7
  token_version scheme died with it; the column stays for rollback safety).
- **Per-user data model**: user_id FKs on profiles (UNIQUE), match_results
  (composite unique user_id+job_id), application_drafts, applications,
  feedback + plain user_id on ai_usage. All NOT NULL.
- **user_id is required and keyword-only** across 12+ functions — the unsafe
  unscoped call is a TypeError at import time.
- **IDOR**: `owns_or_404` fails CLOSED on NULL (a NULL-owner row is nobody's).
- **Rate limits**: sliding-window per user on AI-spending endpoints
  (cv_upload, hunt, match_run, draft_prepare, ai_suggest, send_daily…).
- **GDPR**: DELETE /api/v1/account/delete — Supabase identity dies FIRST
  (503 before any local deletion if that call fails), then the local
  cascade + CV files + rate-limit purge; the users row becomes a TOMBSTONE
  (redacted email, is_active=False) so the ~1h outstanding-token window
  401s instead of resurrecting rows. GET /api/v1/account/export (portability).
- **Cross-tenant dismissal fixed**: dismissals live on match_results.dismissed_reason
  (per-user, per-job), never on shared job_postings.status.
- **RLS two-session story (MIG-WO3, 2026-09-08)**: database-enforced tenancy.
  `get_db` serves `RequestSessionLocal` — on Postgres every transaction
  SETs LOCAL role `authenticated` + `request.jwt.claim.sub` — the
  contextvar's SOLE request-path setter is the VERIFIED
  get_authenticated_user (the old unsigned-decode middleware is retired:
  a client-asserted tenancy key is exactly what RLS must not consume;
  NO sub ⇒ auth.uid() NULL ⇒ the IS NOT NULL policies filter
  everything — fail-closed). `SessionLocal` is the SERVICE factory
  (hunt/scheduler/pipeline/worker/scripts/test seeding): table-owner
  postgres, RLS not enforced, operates the shared pool. HONEST BOUNDARY:
  request-surface CRUD is RLS-enforced; request-SPAWNED machinery (the
  background matcher, hunt-lock sessions) stays service-level because
  it also mutates the shared pool — discipline-enforced there
  (keyword-only user_id + the isolation suite), not RLS.
- **Supabase Oct-30 Data API auto-grant removal (2026-09-23 triage):
  a non-event for us.** supabase-js is auth-only (no `.from()` data
  queries anywhere in the frontend); all data flows through the API on
  direct Postgres. The one real touchpoint — new tables + the
  `authenticated` request path — is already covered by
  `rls_sql.py`'s `ALTER DEFAULT PRIVILEGES` (2026-09-09). House rule
  when a migration ever needs explicit grants: authenticated only —
  NEVER grant to `anon` (its grants were deliberately revoked;
  Supabase's own boilerplate template includes anon and must not be
  copied).
  Policies/grants/the vanilla-PG auth.uid() shim live in
  `app/core/rls_sql.py` (single source: the migration AND conftest's
  stamp_alembic_head apply it — create_all-built schemas skip
  migrations). Trap test (Postgres-only): unscoped SELECT in a no-sub
  request session returns ZERO rows; listener removal leaks
  (revert-checked). Landing was gated on the MIG-WO2 live cutover
  (EXECUTED 2026-09-09; RLS keys on Supabase UUIDs).

## Production infrastructure

- **CI** (.github/workflows/ci.yml): 5 jobs — Backend (ruff + Alembic on Postgres 16 +
  full test suite on both DBs + flow test), Frontend (tsc + next build), Docker
  (build + smoke test), pip-audit (supply-chain), Blueprint (render.yaml invariants).
  CI installs from `requirements.dev.lock` (74 pins = prod lock + pytest/ruff);
  the production Docker images install `requirements.lock` (70 pins) only.
  Dependabot (.github/dependabot.yml) covers pip/npm/github-actions drift.
- **Migration drift guard (WO-25)**: `init_db` refuses to boot when the DB
  is stamped at a revision this build lacks (diagnosis, not a bare hash),
  and on Render only `MIGRATION_BRANCH` (main) builds may apply pending
  migrations — a branch build with pending revisions refuses to boot
  (missing RENDER_GIT_BRANCH fails closed). `.github/workflows/migration-drift.yml`
  (push/PR/every 6h) checks production's stamp via the least-privilege
  `ci_revision_reader` role (`ops/sql/ci_revision_reader.sql` — it needs
  its own RLS policy: alembic_version is deny-all) and the single-head rule.
- **Dockerfile**: python:3.12-slim, non-root user, lockfile-only install,
  ships Alembic for boot migrations.
- **launchd agent**: `com.jobfinderos.backend` — RunAtLoad + KeepAlive.
- **Boot migrations**: Postgres = upgrade head; legacy SQLite = stamp + upgrade.
  Both backends verified (up/down on real Postgres 16, live SQLite migration).

## Score calibration system

- **prompt_version column** on match_results: `AIService.matching_prompt_version()`
  = SHA-256 of the scoring prompt text (format: `m2-<8-char-hash>`). Stored on
  every match row. Cross-version scores are NOT comparable.
- **Dead-band**: `MATCH_DEADBAND_MIN_SCORE=13` vs `MATCH_KEEP_MIN_SCORE=25`
  (`config.py:74,82`). The floor is derived, not chosen: `KEEP_MIN - 2*SD`
  = 25 - 12 = 13. Scores in the band get one re-score, averaged.
  Below 13 = permanent dismiss.
  `dismissed_reason` column tracks why (below_threshold, dead_band_confirmed, etc.).
- **Calibration tests** (tests/test_calibration.py): 4 always-on tests that pin
  the prompt hash (accidental prompt edits break CI), verify dead-band ordering.
  Opt-in live variance check behind `RUN_CALIBRATION=1`.
- **Score variance**: glm-5.1 @ temp 0 has mean spread ~7-10 (measured). Not
  deterministic (MoE routing, batching, GPU order), but tight enough that the
  dead-band catches the borderline cases. Tier bands hold: 80/50/30/25.

## Frontend design system — "The Hunting Console"

- **Token system** (globals.css @theme): ink #0C0E12, surface #12151C, line #1E2330,
  text tiers (hi/mid/low), ONE accent: signal amber #F5A524. Geist Sans + Geist Mono.
- **Sidebar**: expandable groups (Matches→Awaiting/Approved, Applications→Review/Sent),
  collapsible to icon rail (persists), user chip + hunt cycle countdown + Sign out.
- **Hunt Pulse** (signature element): funnel strip (Hunted→Matched→Awaiting→Drafts→Sent)
  with live counts, breathing attention dots, +N delta, next-hunt countdown in header.
- **Match cards**: company tile left, score ring right, salary chip, NEW badge (rolling 24h),
  posted-date chip (red at 21+ days), language badge, tier badge.
- **Applications**: accordion drafts (one open at a time, unsaved chip), Sent page
  with expandable document retrieval (cover letter + CV PDFs forever).
- **Login page**: /login route, form-based, stores JWT in localStorage.

## Frontend patterns (learned the hard way)

- `parseUtcDate(iso)` in utils.ts — API serves naive UTC; `new Date()` treats
  offsetless as local per ECMA-262. All timestamps go through this helper.
- PDF downloads: axios blob fetch (not window.open — carries no Bearer header).
- Error display: `apiErrorMessage(err)` interceptor unwraps backend `detail`.
- Background refresh protection: dirty-ref guard on Profile inputs.
- localStorage keys: `jfos-token` (JWT), `jfos-rail-collapsed` (sidebar state),
  `jfos-lang` (en|sv — written by every language toggle and at sign-in).
- **i18n (EN + SV everywhere a user looks, since 2026-10-12)**: landing,
  login/reset, the console, the onboarding wizard and the privacy notice
  (`/privacy` + `/sv/privacy`). Copy lives in `src/i18n/` — `dict.ts`
  composes `console.ts`, `wizard.ts`, `privacy.ts`; `sv` is typed as
  `en`'s shape. The console has no /sv route: `consoleLocale()` = saved
  `jfos-lang`, else the browser; `useT()`/`useLocale()` from
  `LocaleContext`. Interpolation = dict functions; emphasis = `**x**` via
  `rich()`. Stored API values (language names, work-rights codes,
  feedback categories) stay English — only labels are translated.
  NOT translated: backend error text, AI-written content (match
  reasoning, drafts). Adding UI text means adding BOTH languages —
  `node --test 'tests/**/*.test.ts'` (frontend/, CI step "i18n tests")
  fails on missing/empty sv keys, dropped interpolation args, and
  hard-coded English in the console/wizard/privacy files (opt-out:
  `// i18n-ok: why`).

## Hard-won lessons (don't re-learn these)

1. **Async endpoints + blocking IO = frozen server.** All heavy work via `run_in_threadpool`.
2. **Unhandled exceptions → Starlette 500 → NO CORS headers** → misleading browser errors.
3. **GLM latency is prompt-size × reasoning.** Thinking disabled = ~5s. Small prompts lie.
4. **Live-test every blind-built scraper** — docs always differ from reality.
5. **Python `hash()` is per-process randomized** — never for persistent IDs (MD5 instead).
6. **`datetime.utcnow()` is deprecated** — use `utc_now()` from `app/core/timeutil.py`
   (returns naive-UTC, same storage semantics, no aware/naive mixing).
7. **SQLite create_all hits CircularDependency** with per-user FKs — use Alembic (TestClient).
8. **conftest.py owns DATABASE_URL** — never override from a test module.
9. **Concurrent sessions on this repo will collide** — serialize or branch.
10. **Green CI ≠ correct** — verify by adversarial execution, not proxy signals.

## Open items / next steps

- [x] **MIG-WO2/WO3 live cutover — EXECUTED 2026-09-09**: 4 accounts
      remapped (verified, zero orphans), both Render services deployed,
      frontend deployed with the anon key, SMTP via Resend proven
      (reset email delivered), browser login verified end-to-end with
      all data intact, verify_deployment 6/6. Remaining owner actions:
      hand the 3 remaining temp passwords to their users (printed at
      cutover, stored nowhere); destroy ops/mig_wo2_snapshot.json once
      confident (it carries pre-migration password hashes); fix the
      apex jobfinderos.com DNS (www works, bare domain doesn't
      connect); run Supabase Security Advisor once (RLS lint).
      users.token_version was DROPPED 2026-09-09 (migration
      a9c2e4f6b8d0) after the verified cutover.
- [x] **Hunt cron SUPABASE_URL incident — fixed live 2026-09-11**: the
      MIG-WO2 deploy supplied SUPABASE_URL to the API service but the
      jobfinderos-hunt cron's dashboard row never carried an effective
      value — every cron run 09-09→09-11 died at import on the
      _production_guards fail-fast (the OPS-7 shape it exists to catch;
      ~5 hunts missed, backlog drained same day via a console-triggered
      hunt). Row re-entered on the cron service, run verified green,
      lock clean. Same session found alembic's fileConfig stomping the
      root logger to WARN after init_db (both processes log-blind at
      INFO since boot migrations landed) — fixed in env.py with a
      regression test (red-verified).
- [ ] **WO-25 owner steps (2026-09-28 branch-migration outage)**: a
      WO-19b branch build migrated production ahead of main; every
      main-built hunt died on "Can't locate revision" until PR #116
      merged. Code guard built (see WO-25 execution record). Still to do:
      (1) after deploy, confirm boot logs show `Deploy build: main@<sha>`
      on BOTH services — `<unknown branch>` means the next migration from
      main will be refused; (2) run ops/sql/ci_revision_reader.sql +
      add the PROD_REVISION_READER_URL GitHub secret; (3) point
      jobfinderos-api's deploy branch at main; (4) consider SENTRY_DSN.
- [ ] **Cron env hygiene (2026-09-11 incident follow-up)**: on
      jobfinderos-hunt's Environment tab, still to verify/set:
      TRIAL_DAILY_SCORE_CAP + TRIAL_DAY1_SCORE_CAP (the beta lift was
      meant for BOTH services), REED_API_KEY (absent = UK hunts
      silently skip Reed), and delete the stale AUTH_SECRET row (dead
      config since MIG-WO2). The cron's env also doesn't match its
      render.yaml declaration (unfilled sync:false vars show no row) —
      don't trust the dashboard list as the source of truth.
- [ ] **Restore point-of-collection privacy panels after beta** (owner
      decision 2026-09-01): both PrivacyNotice placements (account box,
      CV upload) removed for the tester phase; /privacy is the disclosure
      of record and stays linked from the login footer. Restore
      `<PrivacyNotice context="cv" />` in CvUpload and the account-box
      placement in login/page.tsx when beta ends — component kept.
      BEFORE restoring: PrivacyNotice is English-only (not in the
      2026-10-12 i18n pass — it renders nowhere) and its processor list
      is stale (says Resend "delivers the applications you approve";
      applications go from the user's own Gmail, Resend only sends
      onboarding mail). Move its copy into i18n/privacy.ts, fix the
      claim, link /sv/privacy for sv, and add it to the scanner FILES.
- [ ] **Beta trial caps are env-lifted** — set TRIAL_DAILY_SCORE_CAP and
      TRIAL_DAY1_SCORE_CAP high on Render (BOTH services) so testers are
      effectively uncapped on the flat-rate GLM subscription key; remove
      the two env vars after beta to reinstate the 25/10 defaults.
- [ ] **Egress fix (2026-09-11) needs deploy — backend first, then
      frontend**: Supabase free-tier egress hit 109% of 5GB in 11 days;
      pg_stat_statements named get_stats' per-poll full-pool scan
      (15,515 scans / 9.69M rows, the 60s status poll) and the Sent
      page's client-side jobs-pool walk (2,081 walks of ~900 rows).
      perf/egress-poll-slimming: stats are pool-version-cached +
      FILTER-aggregated, applications embed their job, hidden tabs
      stop polling. Deploy order is graceful either way (a.job?.title
      falls back to "Job #id") but backend-first ships the field the
      new frontend reads.

- [x] **Re-score the legacy-unversioned matches** — done: 241/243 rows are on
      `m2-62c2452b`, 2 stragglers remain (verified 2026-08-31)
- [x] **Phase 1a-static: landing page** — shipped at `/` with the console
      at `/app` (be9838f), deployed to Pages and verified live.
- [ ] Phase 1c: signup UI, wizard entry from signup, console auth guard polish
- [x] **Composio: connect Gmail** — DONE 2026-08-31: platform key live
      (least-privilege), service on the OFFICIAL SDK (sessions path per
      docs.composio.dev; the old v1 REST client is 410 Gone), composio +
      10 transitive pins added to both locks (superset invariant green),
      Settings UI de-branded to user language, first real tool call
      verified twice (GMAIL_GET_PROFILE → live profile + log id).
      Send-from-own-Gmail as a submit `method` is the follow-up work.
- [ ] Query-subscription model: designed in ROADMAP. NOT urgent — the old
      ">3 concurrent UK users" trigger was Adzuna-shaped and wrong (Adzuna has
      contributed zero rows; Reed carries the UK). Efficiency/UX win, build on
      measured pressure.
- [ ] Adzuna commercial terms: ask at US/AU expansion, not before. In SE/UK
      Adzuna is redundant garnish; in US/AU the aggregators ARE the backbone
      (Indeed's API died 2023; Seek has none and owns Jora). Same email should
      settle the caching/redistribution ToS question that gates shared-fetch.
- [ ] UK test user walkthrough (Profile → Edit setup → GB)
- [x] **JobTech free key for production** — CLOSED 2026-08-31 as
      obsolete: the key-issuing portal is retired (docs repo archived;
      only bare API hosts remain). The JobSearch API operates OPEN and
      keyless — verified at production scale: 63 completed runs, zero
      auth/rate failures ever; live probe returns 200 with no
      rate-limit headers. Reopen only if 429s appear (contact via
      arbetsformedlingen.se APIs page). The scraper still sends the
      `api-key` header automatically if one is ever set.
- [ ] Render dashboard: set the jobfinderos-hunt cron schedule to
      `0 6,18 * * *` (the live schedule fires every 3h; every repo surface
      is already correct and CI-asserted). The ONLY remaining step of
      WO-14 — done 2026-08-31 otherwise (cooldown, trial cap, clamp,
      notices; see its execution record)
- [ ] OFFSITE_BACKUP_TARGET → real target + one restore rehearsal (the
      last human step of MIG-WO0)
- [ ] Deploy: Render (worker) + Cloudflare Pages (frontend) + Postgres.
      The Postgres/auth vendor decision is SETTLED (Supabase consolidation) — see MIGRATION.md (repo root); MIG-WO0 is the first action.
      (Historical: this line and ROADMAP briefly disagreed on Neon vs
      Supabase — resolved in favour of Supabase, see MIGRATION.md. The
      auth question follows the Postgres one:)
      Supabase Postgres makes Supabase Auth nearly free; Neon makes it a
      third vendor for one feature. RLS is available on BOTH and is not a
      reason to pick either (it is a Postgres feature, not a Supabase one).
- [ ] Playwright ATS drivers for structured portal applies (staged, human-confirmed)

## GBrain Configuration (configured 2026-08-30)
- Mode: local-stdio · Engine: pglite (`~/.gbrain/brain.pglite`) · CLI 0.47.6.0 via bun
- MCP registered: no (no `claude` CLI here — register `gbrain serve` manually if a host needs MCP)
- Keyless mode: no embedding key — search is keyword-only. For semantic search: set
  VOYAGE_API_KEY, then `gbrain init --force --pglite --embedding-model voyage:voyage-code-3 --embedding-dimensions 1024`.
- Repo policy: read-write (github.com/agentictony/jobfinderos)

## GBrain Search Guidance (configured by /sync-gbrain)
<!-- gstack-gbrain-search-guidance:start -->

GBrain indexes this repo. Layout (verified 173/173 files vs origin/main 2026-08-30):
- **Pinned code source** (`.gbrain-source` pin): 185 code pages, symbol-aware. All code
  queries (`code-def`, `code-refs`, `code-callers`, `code-callees`, bare `search`) scope
  to it automatically from anywhere in this worktree.
- **default source**: every non-code file as note pages — 24 markdown docs (import slugs
  like `work-orders/wo-16-pricing-and-plans`, root files as `prd-md` etc.), 14 config
  files (ci.yml, Dockerfiles, requirements, plists, env examples), 2 screenshot
  description pages (PNG bytes not stored — no storage backend), plus `project-index`.
  To span BOTH sources: `gbrain search "<terms>" --source __all__`.
- `gbrain import docs` is commit-driven (uncommitted md files are skipped) and skips
  README.md by name. After editing any md/config doc, refresh with
  `gbrain capture --file <path> --source default --slug <slug>`.

⚠️ **NEVER put/capture/delete note pages in the pinned code source.** Path-registered
sources reconcile brain↔filesystem in BOTH directions: on 2026-08-30, note captures in
the pinned source caused gbrain to export pages as root-level `slug.md` files and DELETE
the tracked markdown files (twice — once on capture, once on delete; recovered via
`git checkout`). Code pages are file-derived and safe; free-floating pages are not.

Other limits: `gbrain list` bulk output can intermittently omit rows (verify with
`gbrain get <slug>`); `code-callers` may report `status: indexing` right after a sync
(edges resolve incrementally); `.yaml`/`.sh` are text-chunked only (symbol tools = 0).

<!-- gstack-gbrain-search-guidance:end -->

### End-of-session brain sync — standing step (added 2026-08-30)

After committing, at the end of any work session on this repo, run:

1. `/sync-gbrain` (the gstack orchestrator: `bun run ~/.claude/skills/gstack/bin/gstack-gbrain-sync.ts`) —
   refreshes the code pages. NEVER bare `gbrain sync` against the code pack: it is a
   MARKDOWN importer (2026-08-31: it soft-deleted ~50 code pages and a follow-up
   `--full` imported 23 stray md pages into the pack; repair needed reindex --force).
2. `gbrain import docs` — refresh committed `docs/` pages (skips README.md by name,
   ignores uncommitted files — capture those manually if needed).
3. Re-capture any edited root-level or config file — note snapshots NEVER auto-update:

```bash
gbrain capture --file <path> --source default --slug <slug> --quiet
# slug = lowercase path, leading dot stripped, '/' and '.' → '-':
#   PRD.md                       → prd-md
#   .github/workflows/ci.yml     → github-workflows-ci-yml
#   backend/requirements.txt     → backend-requirements-txt
```

Everything stays in the `default` source. If a search returns stale info after a session,
this checklist was skipped — that's the first thing to check.
