"""
JobPosting model for JobFinderOS.

Extends TalentHive's Job with scrape provenance and application channels.
Jobs arrive from scrapers (Arbeitnow, Remotive, Jobicy, Working Nomads)
or manual entry, then flow through: new -> matched -> approved/rejected -> applied.
"""

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)

from app.core.orm import Base
from app.core.timeutil import utc_now


class JobPosting(Base):
    """A scraped or manually added job posting."""

    __tablename__ = "job_postings"

    id = Column(Integer, primary_key=True, index=True)

    # Provenance — identifies the job across scrape runs
    source = Column(String(50), nullable=False, index=True)  # arbeitnow, remotive, jobicy, workingnomads, manual
    source_id = Column(String(255), nullable=True)  # ID/slug from the source site

    # PIPE-14b: the DB backstop for the ingest dedupe. _job_exists() is
    # a pre-check, not a concurrency control — two runs (manual hunt
    # racing the cron worker) both SELECT nothing and both INSERT, and
    # the shared pool grows duplicate postings that both runs then
    # AI-score. NULL source_id rows (manual jobs) never collide: NULLs
    # are distinct in unique indexes on both SQLite and Postgres.
    __table_args__ = (
        UniqueConstraint("source", "source_id", name="uq_job_postings_source_source_id"),
    )

    # Job content
    title = Column(String(500), nullable=False)
    company = Column(String(255), nullable=True)
    location = Column(String(255), nullable=True)
    remote = Column(Integer, default=0, nullable=False)  # 1/0
    dedupe_key = Column(String(16), nullable=True, index=True)  # cross-board title+company key
    url = Column(String(1000), nullable=False)  # job posting URL
    description = Column(Text, nullable=True)  # Full job description text
    employment_type = Column(String(50), nullable=True)  # full-time, part-time, contract
    salary = Column(String(255), nullable=True)
    tags = Column(Text, nullable=True)  # JSON array of strings
    category = Column(String(255), nullable=True)

    # How to apply
    application_email = Column(String(255), nullable=True)  # direct email apply
    application_url = Column(String(1000), nullable=True)  # ATS/portal apply link

    # Workflow status
    status = Column(String(20), default="new", nullable=False, index=True)
    # new -> matched -> approved | rejected | dismissed -> applied

    published_at = Column(DateTime, nullable=True)
    scraped_at = Column(DateTime, default=utc_now, nullable=False)
    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    # Relationships are defined on MatchResult (backref: match_result) and Application (backref: applications)

    def __repr__(self):
        return f"<JobPosting {self.title} @ {self.company} [{self.source}]>"


class ManualJobCreator(Base):
    """REG3: who created a manual job — one row per manual job posting.

    A per-user fact about a SHARED row, so it lives in its own table and
    job_postings gains no column: the pool's shape is every user's
    contract, and "created by" is one user's relationship to a row all of
    them read. The scope gate's exemption (stored_job_in_user_scope)
    admits a manual job only for the user named here — the blanket
    source-'manual' exemption was reverted precisely because it admitted
    other users' pastes into this user's AI window.

    job_posting_id is the primary key (one creator per manual create) and
    cascades with the job. user_id follows the outcome_proposals/feedback
    convention — plain FK, no ON DELETE action, indexed — because erasure
    tombstones the users row instead of deleting it and removes these rows
    explicitly in the same commit as the rest of the person's rows. A
    manual job with no row here (every manual job created before the
    REG3 migration) is gated exactly as it always was.
    """

    __tablename__ = "manual_job_creators"

    job_posting_id = Column(
        Integer,
        ForeignKey("job_postings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id = Column(Uuid, ForeignKey("users.id"), nullable=False, index=True)

    def __repr__(self):
        return f"<ManualJobCreator job={self.job_posting_id} user={self.user_id}>"
