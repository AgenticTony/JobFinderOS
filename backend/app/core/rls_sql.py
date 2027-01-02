"""MIG-WO3's RLS layer as a callable — the single source of truth.

The alembic migration (20260908_e8f1a3c5d7b9) runs this on upgrade;
init_db() re-runs it after every `upgrade head` (per-boot convergence);
tests/conftest.py's stamp_alembic_head() runs it, because test modules
that rebuild the schema with Base.metadata.create_all and stamp head
produce a HEAD-shaped schema whose tables were never touched by any
migration.

Deliberately dependency-free like core/dburl (importable by alembic
without app config): plain SQL over a DBAPI-capable connection.

Vanilla-Postgres portability: provisions the Supabase-shaped context
(`authenticated` role + auth.uid() shim) when missing — GUARDED, never
replaced: on hosted Supabase auth.uid() is owned by supabase_auth_admin
and a CREATE OR REPLACE from postgres aborts the migration (audit round
3, 2026-09-09 — cutover-fatal); the real function also coalesces the
request.jwt.claims JSON GUC that PostgREST writes, so replacing it
would break the Data API even where ownership allowed it.

Coverage (audit round 3): EVERY table in public carries RLS — either an
own_rows policy (identity tables) or bare ENABLE with NO policy (the
service tables: shared-pool machinery the anon/authenticated roles must
never reach through the Data API; the table owner — the worker/pipeline
connection — bypasses RLS, so operations are unaffected). Supabase's
defaults grant anon/authenticated full DML on public tables, and the
anon key is published to every browser by design: without RLS on those
tables the job pool, scrape bookkeeping and the hunt lock are reachable
with the publishable key alone.
"""

USER_TABLES = [
    "profiles",
    "match_results",
    "application_drafts",
    "applications",
    "feedback",
    "ai_usage",
    # WO-20 outcome layer — user-owned rows (proposals cite the user's
    # own inbox; scan state is per-user). Same own_rows policy shape.
    "outcome_proposals",
    "gmail_scan_state",
    # WO-31: the durable AI job queue — request sessions enqueue and read
    # their own rows; the drainer runs on the service factory.
    "ai_jobs",
    # REG3: who created a manual job — user-owned (one row per manual
    # posting, written by the creating request session), same own_rows
    # policy shape as the rest.
    "manual_job_creators",
]
ALL_RLS_TABLES = USER_TABLES + ["users"]

# Service tables: shared-pool machinery. RLS enabled with NO policies —
# deny-all for anon/authenticated (the Data API path), owner-bypassed
# for the worker/pipeline sessions. job_postings and scrape_runs are
# READ by request sessions (and job_postings INSERTed by manual create),
# so they carry explicit read/insert policies for authenticated.
SHARED_READ_TABLES = ["job_postings", "scrape_runs"]
# Launch gate (launch-plan.md §0.3): the waitlist is shared-pool-shaped
# machinery, not a user table — positions must never be readable through
# the Data API (the queue's very existence is business-sensitive), and
# only the admission gate on the service session writes it.
LOCKED_SERVICE_TABLES = [
    "scrape_watermarks",
    "system_locks",
    "alembic_version",
    "signup_waitlist",
    # Memory of storage keys their files must not outlive. It holds no
    # user_id column (that would put it in the own_rows list and make it
    # readable by request sessions) and no request ever needs it. Written
    # on the service session by the erasure, by a CV upload (the key the
    # profile is about to move off, and the new file's key when the upload
    # fails) and by a draft that is generated again; a key leaves only
    # when its file is gone.
    "pending_file_deletions",
]


def rls_layer_complete(connection) -> bool:
    """True when every public table carries relrowsecurity and the
    identity tables carry own_rows. The cheap pre-check that lets
    ensure_rls skip its ALTER TABLE section on the common boot — ENABLE
    ROW LEVEL SECURITY takes ACCESS EXCLUSIVE per table, and per-boot
    exclusive locks wedge against any idle-in-transaction pooled
    session. Covers EVERY public table (audit round 3): a table without
    RLS is the fail-open state regardless of which list it belongs to."""
    if connection.dialect.name != "postgresql":
        return True
    rows = connection.exec_driver_sql(
        "SELECT c.relname, c.relrowsecurity, "
        "(SELECT count(*) FROM pg_policies p WHERE p.schemaname = 'public' "
        " AND p.tablename = c.relname AND p.policyname = 'own_rows') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r'"
    ).fetchall()
    if not rows:
        return False  # nothing to protect yet — never report complete
    return all(relayed for _name, relayed, _p in rows) and all(
        p == 1 for name, _r, p in rows if name in ALL_RLS_TABLES
    )


def _existing_tables(connection) -> set:
    """Tables that actually exist in public right now.

    The static lists above describe the FINAL schema, but this layer is
    replayed from migrations mid-chain on fresh databases (and by
    remove_rls in downgrades): at 2026-09-08's point in the chain the
    WO-20 tables do not exist yet, and a GRANT naming them aborts the
    whole replay (found by the Postgres CI leg 2026-10-15 — SQLite
    never replays, which is why the suite was green). Per-table
    operations are intersected with this set; the ALL TABLES / DEFAULT
    PRIVILEGES statements above are existence-agnostic and stay as-is.
    Per-boot convergence (init_db) re-applies the layer once every
    table exists, so nothing is left permanently uncovered."""
    rows = connection.exec_driver_sql(
        "SELECT c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r'"
    ).fetchall()
    return {r[0] for r in rows}


def ensure_rls(connection) -> None:
    """Apply the full MIG-WO3 layer: context, grants, RLS, policies.
    Idempotent; no-op on non-PostgreSQL connections. The ALTER/policy
    section is SKIPPED when the layer is already complete — those
    statements take ACCESS EXCLUSIVE locks, and running them on every
    boot (init_db calls this) would wedge against pooled sessions."""
    if connection.dialect.name != "postgresql":
        return

    def run(sql: str) -> None:
        connection.exec_driver_sql(sql)

    # --- Supabase-shaped context, provisioned when absent (vanilla PG) ---
    run(
        "DO $$ BEGIN"
        "  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'authenticated')"
        "  THEN CREATE ROLE authenticated NOLOGIN;"
        "  END IF;"
        "  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'anon')"
        "  THEN CREATE ROLE anon NOLOGIN;"
        "  END IF;"
        "END $$"
    )
    run("CREATE SCHEMA IF NOT EXISTS auth")
    # The shim, GUARDED: only when auth.uid() does not exist. On hosted
    # Supabase it exists and is owned by supabase_auth_admin — CREATE OR
    # REPLACE from postgres aborts (cutover-fatal), and the real body
    # coalesces request.jwt.claims, which ours must never clobber.
    run(
        "DO $$ BEGIN"
        "  IF to_regprocedure('auth.uid()') IS NULL THEN"
        "    CREATE FUNCTION auth.uid() RETURNS uuid"
        " LANGUAGE sql STABLE AS"
        " $f$ SELECT NULLIF(current_setting('request.jwt.claim.sub', true),"
        " '')::uuid $f$;"
        "  END IF;"
        "END $$"
    )

    # --- Grants: authenticated may read the shared pool, write its own ---
    # Only tables that exist at this point in the chain (see
    # _existing_tables); the ALL TABLES / default-privilege grants below
    # pick up everything created later.
    existing = _existing_tables(connection)
    grantable = [t for t in ALL_RLS_TABLES if t in existing]
    run("GRANT USAGE ON SCHEMA public TO authenticated")
    run("GRANT SELECT ON ALL TABLES IN SCHEMA public TO authenticated")
    run("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO authenticated")
    # Launch gate (launch-plan.md §0.3): `users` is the one identity
    # table authenticated may NOT write. With INSERT, a signed-in person
    # creates their own mirror row through Supabase's Data API and the
    # signup cap counts nothing; with UPDATE, an admitted person flips
    # their own is_active off, frees a seat for an accomplice and flips
    # it back. SELECT and DELETE stay granted (an owner reading and
    # clearing their own row is today's shape), and both grants are
    # REVOKED outright because production carries them today — a mere
    # "never grant" would leave every already-deployed database wide
    # open. This whole section re-asserts on every boot, so the revoke
    # is idempotent.
    writable = [t for t in grantable if t != "users"]
    if writable:
        run(
            "GRANT INSERT, UPDATE, DELETE ON "
            + ", ".join(writable)
            + " TO authenticated"
        )
    if "users" in existing:
        run("GRANT DELETE ON users TO authenticated")
        run("REVOKE INSERT, UPDATE ON users FROM authenticated")
    # The ONE shared-pool write a route makes: manual job create
    # (POST /jobs — rate-limited, validated). INSERT only; every other
    # job_postings mutation is worker/pipeline work on the service
    # session, and users must never UPDATE or DELETE shared rows.
    run("GRANT INSERT ON job_postings TO authenticated")

    # Point-in-time grants are not enough (MIG-WO3 review, 2026-09-09):
    # ON ALL TABLES covers what exists NOW — the next migration that
    # adds a table would leave it ungranted, and request sessions would
    # hit "permission denied" on first touch (the exact symptom the
    # conftest stamp path already recorded once). Default privileges
    # cover everything postgres creates in public from here on.
    run(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "GRANT SELECT ON TABLES TO authenticated"
    )
    run(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "GRANT USAGE, SELECT ON SEQUENCES TO authenticated"
    )

    # Security Advisor follow-through (2026-09-09): Supabase's
    # creation-time defaults leave `anon` holding FULL grants on every
    # public table — including TRUNCATE, which RLS does not govern.
    # RLS denies anon all rows today (no anon policies), so nothing
    # leaks, but that is latent exposure: one accidental DISABLE ROW
    # LEVEL SECURITY and the pool is wide open. We never use anon (the
    # browser authenticates via Supabase Auth; the API connects as the
    # table owner), so revoke outright — current tables and future ones.
    run("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon")
    run("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon")
    run(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE ALL ON TABLES FROM anon"
    )
    run(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE ALL ON SEQUENCES FROM anon"
    )
    # Role-scoped blind spot (review, 2026-09-09): ALTER DEFAULT PRIVILEGES
    # without FOR ROLE only rewrites the EXECUTING role's entry. Stock
    # Supabase also installs a supabase_admin-grantor entry granting anon
    # full DML — verified live. Best-effort revoke of that too: postgres is
    # normally NOT a member of supabase_admin, so this may be refused; the
    # exception handler leaves the residual documented rather than
    # boot-fatal. The residual is bounded: our alembic chain creates as
    # postgres (probe-verified 2026-09-09 — tables created by postgres get
    # ZERO anon grants), so only platform-internal objects follow the
    # supabase_admin defaults.
    run(
        "DO $$ BEGIN"
        "  EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin "
        "IN SCHEMA public REVOKE ALL ON TABLES FROM anon';"
        "  EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin "
        "IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon';"
        "EXCEPTION WHEN insufficient_privilege OR undefined_object THEN NULL;"
        "END $$"
    )

    # --- RLS + policies --- (ACCESS EXCLUSIVE per table — the ONLY
    # section gated on completeness: grants above are lock-light and
    # always re-asserted)
    if rls_layer_complete(connection):
        return

    # Per-table, not all-or-nothing (2026-10-16 deploy failure): one new
    # table made the layer "incomplete", and re-running ALTER/POLICY on
    # EVERY table took ACCESS EXCLUSIVE on users/profiles/… — the live
    # API's idle-in-transaction sessions held ACCESS SHARE on them, the
    # migration hit lock_timeout and the build refused to boot. Touch a
    # table only when IT lacks RLS or the policy it needs; a complete
    # table is never re-locked.
    state = _rls_state(connection)

    def lacks_rls(table: str) -> bool:
        return not state.get(table, (False, set()))[0]

    def lacks_policy(table: str, policy: str) -> bool:
        return policy not in state.get(table, (False, set()))[1]

    # Identity tables: own_rows, with the two documented conventions
    # (audit round 3): TO authenticated stops policy evaluation for
    # other roles instead of running the predicate; (select auth.uid())
    # wraps the call in an initPlan the optimizer caches per statement —
    # the point on match_results/ai_usage row counts.
    for table in [t for t in ALL_RLS_TABLES if t in existing]:
        key = "id" if table == "users" else "user_id"
        if lacks_rls(table):
            run(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        if lacks_policy(table, "own_rows"):
            run(
                f"CREATE POLICY own_rows ON {table}"
                f" FOR ALL TO authenticated"
                f" USING ((select auth.uid()) IS NOT NULL AND {key} = (select auth.uid()))"
                f" WITH CHECK ((select auth.uid()) IS NOT NULL AND {key} = (select auth.uid()))"
            )

    # Shared-read tables: readable by authenticated (the request surface
    # reads the pool and scrape bookkeeping), insertable only where a
    # route does it (manual job create). No UPDATE/DELETE, ever.
    for table in [t for t in SHARED_READ_TABLES if t in existing]:
        if lacks_rls(table):
            run(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        if lacks_policy(table, "shared_read"):
            run(
                f"CREATE POLICY shared_read ON {table}"
                f" FOR SELECT TO authenticated USING (true)"
            )
    if "job_postings" in existing and lacks_policy("job_postings", "manual_create"):
        run(
            "CREATE POLICY manual_create ON job_postings"
            " FOR INSERT TO authenticated WITH CHECK (true)"
        )

    # Locked service tables: RLS with NO policy — deny-all for
    # anon/authenticated through the Data API; the owner (worker,
    # pipeline, alembic) bypasses RLS and is unaffected.
    for table in [t for t in LOCKED_SERVICE_TABLES if t in existing]:
        if lacks_rls(table):
            run(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def _rls_state(connection) -> dict:
    """{table: (relrowsecurity, {policy names})} for every public table —
    read from the catalog in one round trip, no locks beyond catalog
    reads."""
    rows = connection.exec_driver_sql(
        "SELECT c.relname, c.relrowsecurity, "
        "COALESCE((SELECT array_agg(p.policyname) FROM pg_policies p "
        "  WHERE p.schemaname = 'public' AND p.tablename = c.relname), '{}') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r'"
    ).fetchall()
    return {name: (bool(rls), set(pols or [])) for name, rls, pols in rows}


def remove_rls(connection) -> None:
    """Drop the policies and disable RLS (the documented rollback:
    additive state, one switch per table). Grants/shim/role stay —
    inert without RLS, and dropping a role holding grants would
    cascade-revoke more than this layer owns. No-op off Postgres."""
    if connection.dialect.name != "postgresql":
        return
    existing = _existing_tables(connection)
    for table in [t for t in ALL_RLS_TABLES if t in existing]:
        connection.exec_driver_sql(f"DROP POLICY IF EXISTS own_rows ON {table}")
        connection.exec_driver_sql(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for table in [t for t in SHARED_READ_TABLES if t in existing]:
        connection.exec_driver_sql(f"DROP POLICY IF EXISTS shared_read ON {table}")
        connection.exec_driver_sql(f"DROP POLICY IF EXISTS manual_create ON {table}")
        connection.exec_driver_sql(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for table in [t for t in LOCKED_SERVICE_TABLES if t in existing]:
        connection.exec_driver_sql(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
