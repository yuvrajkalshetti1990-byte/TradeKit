/** Daily Market-Open Straddle Report domain API (UI_ARCHITECTURE §2/§4).
 *
 * Advisory, read-only. Serves the persisted ledger of the 09:15 ATM short-straddle
 * actuals joined with a snapshot of the AI Decision Engine's factors/prediction
 * (NIFTY only — the AI runs NIFTY-only, so AI fields are null for other indices).
 * Every field is exactly what the backend already computed — no client-side math. */
import { getJson, postJson } from "./http";

/** One factor from the AI "Factors" checklist (PCR / Max Pain / Regime / IV Rank). */
export interface StraddleAiFactor {
  label: string;
  verdict: string;
  displayValue: string | null;
  /** true = agrees with final direction, false = conflicts, null = informational. */
  agree: boolean | null;
}

/** One ledger row = one (tradingDate, index). AI fields are null when the AI
 * engine did not run for that index (everything but NIFTY today). */
export interface StraddleReportRow {
  tradingDate: string;
  indexName: string;
  lotSize: number | null;
  gapPts: number | null;
  spotOpen: number | null;
  atmStrike: number | null;
  yCeClose: number | null;
  yPeClose: number | null;
  yTotal: number | null;
  tCeOpen: number | null;
  tPeOpen: number | null;
  entryTotal: number | null;
  pnl1m: number | null;
  pnl3m: number | null;
  ceSymbol?: string | null;
  peSymbol?: string | null;
  // AI snapshot (NIFTY only)
  aiDirection: string | null;
  aiConfidence: number | null;
  aiStrategyRec: string | null;
  aiPremiumOutlook: string | null;
  aiFactors: StraddleAiFactor[] | null;
  // Post-close (15:45) enrichment
  directionHit: number | null;
  actualOpenMovePct: number | null;
  createdAt?: string | null;
  updatedAt?: string | null;
}

export interface StraddleReportResponse {
  status: string;
  index: string;
  rows: StraddleReportRow[];
}

export function getStraddleReport(index: string, limit = 30) {
  return getJson<StraddleReportResponse>(
    `/api/v1/backtest/straddle-report?index=${encodeURIComponent(index)}&limit=${limit}`,
  );
}

/** Result of a manual generate. `status` is "empty" when Fyers returned no data
 *  for every instrument — that is a legitimate outcome (holiday, or the history
 *  API lagging), not an error, so the UI reports it rather than failing. */
export interface StraddleGenerateResponse {
  status: string;
  date?: string;
  written?: string[];
  skipped?: string[];
  message?: string;
}

/** Generate/regenerate the ledger for a trading date (default: today IST).
 *
 *  The 09:20 scheduler hook depends on Fyers `history` being up at that minute;
 *  when it is not, the day produces no rows. The scheduler now retries itself,
 *  but this is the immediate operator-triggered path. Backend-side it is an
 *  UPSERT, so re-running is safe: it never duplicates a row and never touches
 *  strategy state or places orders. */
export function generateStraddleReport(date?: string) {
  const q = date ? `?date=${encodeURIComponent(date)}` : "";
  return postJson(`/api/v1/backtest/straddle-report/generate${q}`);
}
