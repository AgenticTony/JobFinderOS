'use client';

// Match card — expandable recommendation with the approval workflow.
// After approval, the user prepares a tailored application (draft stage);
// cover notes are no longer shown here — they're generated per-application
// in the Applications view instead.

import { useId, useState } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import {
  ArrowRight,
  Briefcase,
  Check,
  ChevronDown,
  ExternalLink,
  FileText,
  Sparkles,
  X,
} from 'lucide-react';
import type { Match } from '@/types';
import ScoreRing from './ScoreRing';
import TierBadge from './TierBadge';
import AdzunaAttribution from './AdzunaAttribution';
import { cn, parseUtcDate, timeAgo } from '@/lib/utils';
import { useT } from '@/i18n/LocaleContext';

interface Props {
  match: Match;
  onDecision: (matchId: number, decision: 'approved' | 'rejected') => Promise<void>;
  onPrepare: (jobId: number) => Promise<void>;
  onReview?: () => void; // jump to the draft review (approved + already drafted)
  prepared?: boolean;
}

export default function MatchCard({ match, onDecision, onPrepare, onReview, prepared }: Props) {
  const tc = useT().console;
  const t = tc.matchCard;
  const [expanded, setExpanded] = useState(false);
  // FE-9: keyboard-operable accordion — real <button> header (Enter/Space
  // toggle natively) wired to the detail panel via aria-expanded/aria-controls.
  const panelId = useId();
  const [busy, setBusy] = useState<string | null>(null);
  // Rolling 24h "new" — decays per-card instead of everything going stale at
  // midnight; recomputed on every data refresh.
  const isNew = Date.now() - parseUtcDate(match.created_at).getTime() < 24 * 60 * 60 * 1000;
  // Posting age (when the board publishes it) — old postings get a red hint
  const postedMs = match.job?.published_at
    ? Date.now() - parseUtcDate(match.job.published_at).getTime()
    : null;
  const postedAgeDays = postedMs !== null ? Math.floor(postedMs / 86_400_000) : null;
  const postedStale = postedAgeDays !== null && postedAgeDays >= 21;

  const handleDecision = async (decision: 'approved' | 'rejected') => {
    setBusy(decision);
    try {
      await onDecision(match.id, decision);
    } finally {
      setBusy(null);
    }
  };

  const handlePrepare = async () => {
    setBusy('prepare');
    try {
      await onPrepare(match.job_id);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="rounded-xl border border-line bg-surface/80 transition-colors hover:border-line-2">
      {/* Header row — job-board convention: company tile left, score right.
          FE-9: real <button> so keyboard users can open a match (Tailwind
          preflight gives buttons inherited font/color + transparent
          background, so it renders exactly like the old <div>). */}
      <button
        type="button"
        className="flex w-full cursor-pointer items-center gap-3.5 p-4 text-left"
        onClick={() => setExpanded(!expanded)}
        aria-expanded={expanded}
        aria-controls={panelId}
      >
        <span
          className="num flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-line bg-surface-2 text-sm font-semibold text-mid"
          aria-hidden
        >
          {match.job?.company?.trim()?.[0]?.toUpperCase() ?? <Briefcase className="h-4 w-4" />}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            {/* min-w-0: without it the nowrap truncate title cannot shrink
                inside this flex-wrap row, and it sizes whole ancestor
                grids to its full one-line width (sideways page scroll). */}
            <h3 className="min-w-0 truncate font-semibold text-hi">
              {match.job?.title ?? t.unknownJob}
            </h3>
            <TierBadge tier={match.tier} />
            {match.recommendation === 'apply' && (
              <span className="inline-flex items-center gap-1 rounded-full bg-signal/15 px-2 py-0.5 text-xs font-medium text-signal">
                <Sparkles className="h-3 w-3" /> {t.aiApply}
              </span>
            )}
            {match.decision === 'approved' && (
              <span className="rounded-full bg-ok/15 px-2 py-0.5 text-xs text-ok">{t.approved}</span>
            )}
            {match.decision === 'rejected' && (
              <span className="rounded-full bg-surface-2 px-2 py-0.5 text-xs text-mid">{t.rejected}</span>
            )}
            {prepared && (
              <span className="rounded-full bg-info/15 px-2 py-0.5 text-xs text-info">
                <FileText className="mr-1 inline h-3 w-3" />
                {t.drafted}
              </span>
            )}
          </div>
          <p className="mt-0.5 truncate text-sm text-mid">
            {[match.job?.company, match.job?.location, match.job?.remote ? t.remote : null, match.job?.source]
              .filter(Boolean)
              .join(' · ')}
            {match.job?.source === 'adzuna' && <AdzunaAttribution />}
          </p>
          <p className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-low">
            {match.job?.salary && (
              <span className="num rounded border border-line bg-surface-2 px-1.5 py-0.5">
                {match.job.salary}
              </span>
            )}
            {isNew && (
              <span className="rounded bg-signal/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-signal">
                {t.new}
              </span>
            )}
            <span>{t.matched(timeAgo(match.created_at, tc.time))}</span>
            {match.eligibility === 'verified' && (
              <span
                className="rounded bg-ok/10 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-ok"
                title={match.eligibility_note ?? undefined}
              >
                {t.rightsVerified}
              </span>
            )}
            {match.eligibility === 'unverified' && match.eligibility_note && (
              <span
                className="rounded bg-signal/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-signal"
                title={match.eligibility_note}
              >
                {t.rightsUnverified}
              </span>
            )}
            {/* WO-19 part C: the posting requires a language the profile
                doesn't declare — flagged, never dropped. Same amber chip
                shape as the unverified eligibility flag; the note (which
                languages, the requiring sentence, the profile's list) is
                the title. Null whenever nothing needs flagging. */}
            {match.language_note && (
              <span
                className="rounded bg-signal/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-signal"
                title={match.language_note}
              >
                {t.languageRequired}
              </span>
            )}
            {postedAgeDays !== null && (
              <span className={cn('num rounded px-1.5 py-0.5', postedStale ? 'bg-bad/10 text-bad' : '')}>
                {t.posted(postedAgeDays)}
              </span>
            )}
          </p>
        </div>
        {/* The 64px ring eats a third of a phone-width row; 48px below sm
            leaves the title the room it needs. Same ring, one size down. */}
        <span className="inline-flex sm:hidden">
          <ScoreRing score={match.score} size={48} />
        </span>
        <span className="hidden sm:inline-flex">
          <ScoreRing score={match.score} />
        </span>
        <ChevronDown
          className={cn('h-5 w-5 shrink-0 text-low transition-transform', expanded && 'rotate-180')}
        />
      </button>

      {/* Expanded detail */}
      <AnimatePresence>
        {expanded && (
          <motion.div
            id={panelId}
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            className="overflow-hidden border-t border-line"
          >
            <div className="space-y-4 p-4">
              {match.reasoning && (
                <p className="text-sm leading-relaxed text-mid">{match.reasoning}</p>
              )}

              <div className="grid gap-3 sm:grid-cols-3">
                <SkillChips label={t.youHave} skills={match.matched_skills} tone="ok" />
                <SkillChips label={t.theyWant} skills={match.missing_skills} tone="bad" />
                <SkillChips label={t.transferable} skills={match.transferable_skills} tone="info" />
              </div>

              {/* Actions */}
              <div className="flex flex-wrap items-center gap-2">
                {!match.decision && (
                  <>
                    <button
                      onClick={() => handleDecision('approved')}
                      disabled={busy !== null}
                      className="inline-flex items-center gap-1.5 rounded-lg bg-signal px-3.5 py-2 text-sm font-semibold text-ink transition hover:bg-signal/90 active:scale-[0.98] disabled:opacity-50"
                    >
                      <Check className="h-4 w-4" /> {t.approve}
                    </button>
                    <button
                      onClick={() => handleDecision('rejected')}
                      disabled={busy !== null}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-line px-3.5 py-2 text-sm text-mid transition-colors hover:border-line-2 hover:text-hi disabled:opacity-50"
                    >
                      <X className="h-4 w-4" /> {t.pass}
                    </button>
                  </>
                )}

                {match.decision === 'approved' && !prepared && (
                  <button
                    onClick={handlePrepare}
                    disabled={busy !== null}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-signal px-3.5 py-2 text-sm font-semibold text-ink transition hover:bg-signal/90 active:scale-[0.98] disabled:opacity-50"
                  >
                    <FileText className="h-4 w-4" />
                    {busy === 'prepare' ? t.tailoring : t.prepare}
                  </button>
                )}

                {match.decision === 'approved' && prepared && onReview && (
                  <button
                    onClick={onReview}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-signal px-3.5 py-2 text-sm font-semibold text-ink transition hover:bg-signal/90 active:scale-[0.98]"
                  >
                    {t.reviewSend} <ArrowRight className="h-4 w-4" />
                  </button>
                )}

                {match.job?.url && (
                  <a
                    href={match.job.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1.5 rounded-lg px-3 py-2 text-sm text-low transition-colors hover:text-mid"
                  >
                    <ExternalLink className="h-4 w-4" /> {t.viewPosting}
                  </a>
                )}
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

function SkillChips({ label, skills, tone }: { label: string; skills: string[]; tone: 'ok' | 'bad' | 'info' }) {
  const tones = {
    ok: 'bg-ok/10 text-ok border-ok/20',
    bad: 'bg-bad/10 text-bad border-bad/20',
    info: 'bg-info/10 text-info border-info/20',
  };
  return (
    <div>
      <p className="mb-1.5 text-[10px] font-medium uppercase tracking-[0.14em] text-low">{label}</p>
      <div className="flex flex-wrap gap-1.5">
        {skills.length ? (
          skills.slice(0, 8).map((s) => (
            <span key={s} className={cn('rounded-md border px-2 py-0.5 text-xs', tones[tone])}>
              {s}
            </span>
          ))
        ) : (
          <span className="text-xs text-low">—</span>
        )}
      </div>
    </div>
  );
}
