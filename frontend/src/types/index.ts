// Shared types for JobFinderOS frontend

export type Tier = 'excellent_match' | 'good_match' | 'stretch' | 'poor_match';
export type Recommendation = 'apply' | 'maybe' | 'skip';
export type JobStatus = 'new' | 'matched' | 'approved' | 'rejected' | 'dismissed' | 'applied';
export type ApplicationMethod = 'email' | 'browser' | 'manual';
export type ApplicationStatus = 'queued' | 'sent' | 'failed' | 'manual_pending';

export interface Job {
  id: number;
  source: string;
  source_id: string | null;
  title: string;
  company: string | null;
  location: string | null;
  remote: boolean;
  url: string;
  employment_type: string | null;
  salary: string | null;
  status: JobStatus;
  application_email: string | null;
  application_url: string | null;
  published_at: string | null;
  scraped_at: string;
  tags: string[];
}

export interface Match {
  id: number;
  job_id: number;
  score: number;
  // WO-19 part B: 'verified' | 'unverified' (ineligible never reaches a
  // card); note carries why, null = silent-plain (no chip rendered)
  eligibility?: string | null;
  eligibility_note?: string | null;
  // WO-19 part C: read-time required-language note — the posting asks
  // for a language the profile doesn't declare. Computed on read, never
  // stored: null = nothing to flag.
  language_note?: string | null;
  tier: Tier;
  reasoning: string | null;
  matched_skills: string[];
  missing_skills: string[];
  transferable_skills: string[];
  recommendation: Recommendation | null;
  confidence: string | null;
  decision: 'approved' | 'rejected' | null;
  decided_at: string | null;
  created_at: string;
  job: Job | null;
}

export type OutcomeStatus =
  | 'drafted'
  | 'applied'
  | 'interview'
  | 'offer'
  | 'hired'
  | 'rejected'
  | 'no_response'
  | 'offer_declined'
  | 'withdrawn';

export type OutcomeSource = 'manual' | 'reply_detection' | 'sweep';

export interface Application {
  id: number;
  job_id: number;
  match_id: number | null;
  draft_id: number | null;
  method: ApplicationMethod;
  status: ApplicationStatus;
  subject: string | null;
  body: string | null;
  target_email: string | null;
  apply_url: string | null;
  sent_at: string | null;
  error: string | null;
  // WO-20 outcome layer — the employer-side lifecycle, parallel to the
  // send-side `status` above (the two are never conflated).
  outcome_status?: OutcomeStatus | null;
  outcome_source?: OutcomeSource | null;
  outcome_note?: string | null;
  resolved_at?: string | null;
  follow_up_of_id?: number | null;
  created_at: string;
  // Embedded by the backend since the 2026-09-11 egress fix (the Sent
  // page used to join this client-side by walking the whole jobs pool)
  job?: Job | null;
}

// WO-20 propose-then-confirm: a detected (or swept) outcome change,
// cited with its evidence, awaiting the user's approve/dismiss.
export interface OutcomeProposal {
  id: number;
  application_id: number;
  job_id: number | null;
  proposed_status: OutcomeStatus;
  source: 'reply_detection' | 'sweep';
  evidence_message_id: string | null;
  evidence_from: string | null;
  evidence_subject: string | null;
  evidence_received_at: string | null;
  reason: string | null;
  decision: 'approved' | 'dismissed' | null;
  decided_at: string | null;
  created_at: string;
}

export interface OutcomeNudges {
  deadlines: Array<{
    draft_id: number;
    job_id: number;
    title: string;
    company: string | null;
    days_left: number;
    level: 'urgent' | 'passed';
  }>;
  follow_ups: Array<{
    application_id: number;
    job_id: number;
    days_quiet: number;
    follow_up_count: number;
  }>;
  confirm_applied: Array<{ application_id: number; job_id: number }>;
  pending_proposals: number;
  thresholds: {
    deadline_urgent_days: number;
    follow_up_quiet_days: number;
    follow_up_max: number;
    quiet_sweep_days: number;
  };
}

export interface OutcomeStats {
  sent_total: number;
  responded_total: number;
  response_rate: number | null;
  interview_total: number;
  interview_rate: number | null;
  no_response_total: number;
  avg_days_to_first_response: number | null;
  outcome_counts: Record<string, number>;
}

// WO-31: one queued AI job (tailor / recheck / extract / suggest). The
// drainer completes it; provider load keeps it queued, never failed.
export interface AiJob {
  id: number;
  kind: 'tailor' | 'recheck' | 'extract' | 'suggest' | 'match';
  status: 'queued' | 'running' | 'done' | 'failed';
  position: number; // queued jobs ahead; shown only when > 0
  eta_minutes: number | null; // an estimate, never a promise
  paused_until: string | null; // provider quota window (naive UTC)
  error: string | null; // failed only — non-load causes, with an action
  result?: unknown;
}

export interface ApplicationDraft {
  id: number;
  job_id: number;
  match_id: number | null;
  cover_letter: string | null;
  tailored_cv: string | null;
  changes_summary: string[];
  status: 'queued' | 'drafting' | 'ready' | 'submitted' | 'failed';
  error: string | null;
  // WO-31: the draft's active tailor/recheck job, or null
  queue?: AiJob | null;
  // WO-01 fabrication guard findings. Since WO-23 a BLOCKED draft also
  // persists its high findings (the recovery UI's content) — consumers
  // showing the advisory panel must filter tier === 'advisory'.
  fabrication_findings: { kind: string; value: string; context: string; tier: string }[];
  fabrication_retries: number;
  fabrication_blocked: boolean;
  // WO-23 recovery: per-claim "This is true — keep it" records (never
  // cleared) + when the draft recovered to ready. fabrication_blocked
  // stays true through recovery — the raw fabrication-rate data.
  // context = the finding's extraction sentence — variant resolution
  // keys on it (review fix R2: containment alone was a whole-draft
  // override; "e" or a pasted document matched every claim).
  fabrication_attested: { claim: string; context?: string; at: string; saved_to_profile: boolean }[];
  fabrication_resolved_at: string | null;
  created_at: string;
  updated_at: string;
  job: Job | null;
}

export interface Profile {
  id: number;
  full_name: string | null;
  email: string | null;
  phone: string | null;
  location: string | null;
  professional_title: string | null;
  cv_file_name: string | null;
  experience_years: number | null;
  ai_summary: string | null;
  preferred_roles: string[];
  preferred_locations: string | null;
  remote_ok: boolean;
  min_salary: string | null;
  exclude_keywords: string[];
  // WO-23: true-but-not-on-the-CV facts — rendered into the generator's
  // prompt AND the guard's source by build_profile_context.
  vouched_facts: string[];
  // WO-19 part B: citizen_or_pr | eu_right | needs_sponsorship | prefer_not_say…
  work_rights?: string | null;
  // WO-31: the CV-reading job while queued/running, or its recent failure
  extraction?: AiJob | null;
  onboarded: boolean;
  country: string | null;
  region: string | null;
  municipality: string | null;
  municipalities?: string[];
  search_radius_km?: number | null;
  remote_only: boolean;
  include_remote: boolean;
  search_queries: string[];
  occupation_codes?: OccupationSuggestion[]; // [{code,label}]
  languages: string[];
  skills: { name: string; level?: string }[];
  recent_roles: { title?: string; company?: string; period?: string; highlights?: string }[];
  education: { degree?: string; field?: string; institution?: string; year?: string }[];
  certifications: string[];
  keywords: string[];
  created_at: string;
  updated_at: string;
}

export interface OnboardingPayload {
  country: string;
  region?: string | null;
  municipality?: string | null; // legacy single (first of the list)
  municipalities?: string[];    // strict scope; empty = whole region
  search_radius_km?: number | null; // commute zone around the first city (km)
  remote_only: boolean;
  include_remote: boolean;
  search_queries: string[];
  occupation_codes?: string[];  // taxonomy concept codes (SE) — validated server-side
  languages: string[];
  // WO-19 part B: enum-validated server-side; prefer_not_say = unverified-everywhere
  work_rights?: string;
}

export interface OccupationSuggestion {
  code: string;
  label: string;
}

export interface GeoData {
  countries: { code: string; name: string; flag: string }[];
  geo: Record<string, Record<string, string[]>>;
  radius_supported?: string[]; // towns with a centroid for the radius control
}

export type SearchMode = 'field' | 'adjacent' | 'widen';

export interface QuerySuggestions {
  country: string;
  mode: SearchMode;
  from_your_experience: string[];
  worth_a_look: { query: string; why: string }[];
  occupation_suggestions?: OccupationSuggestion[]; // SE taxonomy codes
}

export interface Stats {
  jobs_total: number;
  jobs_last_24h: number;
  jobs_matched: number;
  jobs_approved: number;
  jobs_rejected: number;
  jobs_applied: number;
  matches_total: number;
  matches_excellent: number;
  matches_good: number;
  matches_pending_decision: number;
  applications_total: number;
  applications_sent: number;
  applications_manual_pending: number;
  applications_failed: number;
}

export interface ProfileStatus {
  has_profile: boolean;
  has_cv_text: boolean;
  ai_enabled: boolean;
  email_apply_enabled: boolean;
  stats: Stats;
}

export interface ScrapeSummary {
  source: string;
  status: string;
  jobs_found: number;
  jobs_new: number;
  error: string | null;
}

export interface MatchSummary {
  status: string;
  jobs_considered: number;
  matches_created: number;
  skipped_no_profile?: boolean;
  error?: string | null;
}

export interface PipelineRunResponse {
  scrape: ScrapeSummary[];
  match: MatchSummary | null;
  top_matches: Match[];
}

export interface ComposioAccount {
  id: string;
  app_name: string;
  status: string;
  created_at: string | null;
}

export interface IntegrationsStatus {
  composio: {
    configured: boolean;
    /** false = status UNKNOWN (provider unreachable), NOT "not connected" */
    reachable?: boolean;
    accounts: ComposioAccount[];
  };
}

export interface PipelineStatusResponse {
  sources_available: string[];
  sources_enabled: string[];
  scheduler_enabled: boolean;
  scrape_interval_minutes: number;
  next_run_at: string | null;
  matching_running: boolean;
  stats: Stats;
  recent_runs: {
    source: string;
    status: string;
    jobs_found: number;
    jobs_new: number;
    error: string | null;
    started_at: string;
  }[];
}
