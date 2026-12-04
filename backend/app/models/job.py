"""
JobPosting model for JobFinderOS.

Extends TalentHive's Job with scrape provenance and application channels.
Jobs arrive from scrapers (Arbeitnow, Remotive, Jobicy, Working Nomads)
or manual entry, then flow through: new -> matched -> approved/rejected -> applied.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid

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
    """REG3 (2026-12-04): who pasted a manual job — per-user data, never
    a column on the shared job_postings row.

    The PIPE-16 scope gate skipped manual jobs for everyone, including
    their own creator (manual pastes carry blank/loose locations by
    design). Exempting them needed the creator's identity, and putting
    it on job_postings would have made one user's paste visible
    bookkeeping for every other tenant of the shared pool. This table is
    the outcome_proposals/feedback shape instead: user-owned rows under
    the own_rows RLS policy, invisible to other request sessions.

    job_posting_id is the primary key — a manual job has at most one
    creator. The CASCADE follows job_postings (a purged posting takes
    its creator row); the users FK deliberately carries NO on-delete
    action, because erasure TOMBSTONES the users row (MIG-WO2) and
    deletes these rows explicitly in _erase_local_rows (AC-4).
    """

    __tablename__ = "manual_job_creators"

    job_posting_id = Column(
        Integer, ForeignKey("job_postings.id", ondelete="CASCADE"), primary_key=True
    )
    user_id = Column(Uuid, ForeignKey("users.id"), nullable=False, index=True)

    def __repr__(self):
        return f"<ManualJobCreator job={self.job_posting_id} user={self.user_id}>"
