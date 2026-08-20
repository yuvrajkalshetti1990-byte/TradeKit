'use client';

/**
 * AiIntelView — the Trade-tab "AI" view container (design §8.1, execution
 * plan PR-10). Owns ALL AI-view state and polling; page.tsx gains only the
 * tab entry (Architecture Law #1 — the frontend never computes strategy
 * state, so this container only ever displays what the backend already
 * decided).
 *
 * This component is only ever mounted while its tab is active (page.tsx
 * renders it exactly like TradingChart/ValidationDashboard — conditionally,
 * never alongside the mobile tree) — mounting/unmounting with the tab switch
 * is what stops polling when the tab isn't visible; no separate `enabled`
 * flag is needed for that.
 *
 * Polling cadence: 5s during the 09:00-15:30 IST session, 60s off-session
 * (design §8's stated cadence) — computed from the browser clock via the
 * Asia/Kolkata IANA zone, which all evergreen browsers support natively.
 */

import { useState, useCallback } from 'react';
import { usePolling } from '@/hooks/usePolling';
import { getAiToday, getAiPredictions, getAiStatus, getAiTimeline, getAiScoreboard } from '@/services/aiIntel';
import type {
  AiTodayResponse, AiPredictionsResponse, AiStatusResponse, AiTimelineRow, AiScoreboardResponse,
} from '@/services/aiIntel';
import { getOpeningMoveToday, getOpeningMoveScorecard } from '@/services/openingMove';
import type { OpeningMoveTodayResponse, OpeningMoveScorecardResponse } from '@/services/openingMove';
import AiTodayCard from './AiTodayCard';
import OpeningMoveCard from './OpeningMoveCard';
import AiAgreementStrip from './AiAgreementStrip';
import AiHistoryTable from './AiHistoryTable';
import AiRunStatus from './AiRunStatus';
import AiConfidenceChart from './AiConfidenceChart';
import AiScoreboard from './AiScoreboard';

const SESSION_START_MIN = 9 * 60;        // 09:00 IST
const SESSION_END_MIN = 15 * 60 + 30;    // 15:30 IST
const IN_SESSION_POLL_MS = 5000;
const OFF_SESSION_POLL_MS = 60000;
const HISTORY_PAGE_SIZE = 20;

function isWithinAiSession(): boolean {
  const nowIst = new Date(new Date().toLocaleString('en-US', { timeZone: 'Asia/Kolkata' }));
  const minutes = nowIst.getHours() * 60 + nowIst.getMinutes();
  return minutes >= SESSION_START_MIN && minutes <= SESSION_END_MIN;
}

export default function AiIntelView({ index }: { index: string }) {
  const [today, setToday] = useState<AiTodayResponse['data'] | null>(null);
  const [history, setHistory] = useState<AiPredictionsResponse['data'] | null>(null);
  const [status, setStatus] = useState<AiStatusResponse['data'] | null>(null);
  const [timeline, setTimeline] = useState<AiTimelineRow[]>([]);
  const [scoreboard, setScoreboard] = useState<AiScoreboardResponse['data'] | null>(null);
  const [historyPage, setHistoryPage] = useState(1);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [openingMove, setOpeningMove] = useState<OpeningMoveTodayResponse['data'] | null>(null);
  const [openingMoveScorecard, setOpeningMoveScorecard] =
    useState<OpeningMoveScorecardResponse['data'] | null>(null);

  const pollMs = isWithinAiSession() ? IN_SESSION_POLL_MS : OFF_SESSION_POLL_MS;

  const refreshToday = useCallback(async (isCancelled: () => boolean) => {
    const res = await getAiToday(index);
    if (isCancelled()) return;
    if (res) {
      setToday(res.data);
      setLoadError(null);
    } else {
      setLoadError('Unable to reach the AI engine status endpoint.');
    }
  }, [index]);

  const refreshStatus = useCallback(async (isCancelled: () => boolean) => {
    const res = await getAiStatus();
    if (isCancelled()) return;
    if (res) setStatus(res.data);
  }, []);

  const refreshHistory = useCallback(async (isCancelled: () => boolean) => {
    const res = await getAiPredictions(index, historyPage, HISTORY_PAGE_SIZE);
    if (isCancelled()) return;
    if (res) setHistory(res.data);
  }, [index, historyPage]);

  const refreshTimeline = useCallback(async (isCancelled: () => boolean) => {
    const res = await getAiTimeline(index);
    if (isCancelled()) return;
    if (res) setTimeline(res.data.timeline);
  }, [index]);

  const refreshScoreboard = useCallback(async (isCancelled: () => boolean) => {
    const res = await getAiScoreboard(index);
    if (isCancelled()) return;
    if (res) setScoreboard(res.data);
  }, [index]);

  const refreshOpeningMove = useCallback(async (isCancelled: () => boolean) => {
    const res = await getOpeningMoveToday(index);
    if (isCancelled()) return;
    if (res) setOpeningMove(res.data);
  }, [index]);

  const refreshOpeningMoveScorecard = useCallback(async (isCancelled: () => boolean) => {
    const res = await getOpeningMoveScorecard(index);
    if (isCancelled()) return;
    if (res) setOpeningMoveScorecard(res.data);
  }, [index]);

  // /today and /status: continuous polling at the session-aware cadence.
  usePolling(refreshToday, pollMs, { deps: [index, pollMs] });
  // Opening Move: session cadence (prediction lands 09:11–09:13, outcomes ~09:20);
  // scorecard changes at most once/day → slow poll.
  usePolling(refreshOpeningMove, pollMs, { deps: [index, pollMs] });
  usePolling(refreshOpeningMoveScorecard, OFF_SESSION_POLL_MS, { deps: [index], immediate: true });
  usePolling(refreshStatus, pollMs, { deps: [pollMs] });
  // /timeline: same session-aware cadence — it's the confidence chart's live feed.
  usePolling(refreshTimeline, pollMs, { deps: [index, pollMs] });

  // /predictions, /scoreboard: on tab mount + slow poll only — both are
  // daily-aggregate reads that don't need session-cadence refresh (design
  // §8: "on tab open + pagination, no polling" for history; scoreboard data
  // only changes once/day, after Stage E's 15:45 post-close run).
  usePolling(refreshHistory, OFF_SESSION_POLL_MS, {
    deps: [index, historyPage],
    immediate: true,
  });
  usePolling(refreshScoreboard, OFF_SESSION_POLL_MS, { deps: [index], immediate: true });

  return (
    <div className="space-y-3">
      {loadError && (
        <div
          className="tk-table-wrap p-2 text-[11px]"
          style={{ color: 'var(--bear)' }}
        >
          {loadError}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <AiTodayCard phaseLabel="Phase 1 · Pre-Open" prediction={today?.predictions.phase1 ?? null} />
        <AiTodayCard phaseLabel="Phase 2 · Early Session" prediction={today?.predictions.phase2 ?? null} />
      </div>

      {today?.agreement && (
        <AiAgreementStrip
          agreement={today.agreement}
          index={index}
          tradingDate={today.tradingDate}
          onApplied={() => refreshToday(() => false)}
        />
      )}

      <OpeningMoveCard
        prediction={openingMove?.prediction ?? null}
        outcomes={openingMove?.outcomes ?? []}
        outcomeSessions={openingMove?.outcomeSessions ?? 0}
        observationSessions={openingMove?.observationSessions ?? 10}
        observationMode={openingMove?.observationMode ?? true}
        methods={openingMoveScorecard?.methods ?? null}
      />

      <AiRunStatus status={status} index={index} onRerun={() => refreshToday(() => false)} />

      <AiConfidenceChart timeline={timeline} />

      <div>
        <div className="tk-th !bg-transparent !border-0 !p-0 mb-1">History</div>
        <AiHistoryTable
          predictions={history?.predictions ?? []}
          page={history?.page ?? historyPage}
          pageSize={history?.pageSize ?? HISTORY_PAGE_SIZE}
          total={history?.total ?? 0}
          onPageChange={setHistoryPage}
        />
      </div>

      <div>
        <div className="tk-th !bg-transparent !border-0 !p-0 mb-1">Scoreboard</div>
        <AiScoreboard scoreboard={scoreboard} />
      </div>
    </div>
  );
}
