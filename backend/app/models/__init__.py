"""SQLAlchemy models for JobFinderOS."""

from app.models.ai_job import AIJob  # noqa: F401 — registered on Base
from app.models.ai_usage import AIUsage  # noqa: F401 — registered on Base
from app.models.application import Application
from app.models.draft import ApplicationDraft
from app.models.feedback import Feedback  # noqa: F401 — registered on Base
from app.models.job import JobPosting, ManualJobCreator
from app.models.match import MatchResult
from app.models.outcome import GmailScanState, OutcomeProposal
from app.models.pending_file_deletion import PendingFileDeletion  # noqa: F401 — registered on Base
from app.models.profile import Profile
from app.models.scrape_run import ScrapeRun
from app.models.scrape_watermark import ScrapeWatermark  # noqa: F401
from app.models.signup_waitlist import SignupWaitlist
from app.models.system_lock import SystemLock  # noqa: F401
from app.models.user import User

__all__ = [
    "AIJob",
    "Feedback",
    "Profile",
    "JobPosting",
    "ManualJobCreator",
    "MatchResult",
    "ApplicationDraft",
    "Application",
    "GmailScanState",
    "OutcomeProposal",
    "PendingFileDeletion",
    "ScrapeRun",
    "SignupWaitlist",
    "User",
]
