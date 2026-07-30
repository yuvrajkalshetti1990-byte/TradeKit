/** AI Market Intelligence Engine domain API surface (UI_ARCHITECTURE §2/§4).
 * Advisory-only, read-only except the rate-limited manual re-run trigger.
 * Never computes strategy state client-side (Architecture Law #1) — every
 * field here is exactly what the backend already decided. */
import { getJson, postJson, putJson, del } from "./http";

export interface AiStrikeCandidate {
  label: string;
  role: string;
  strike: number;
  offset?: number;
  rationale?: string;
}

export interface AiEvidenceClaim {
  metric: string;
  claimedValue: number | string | null;
  note?: string | null;
}

/** Always-visible "Factors" checklist (rules-engine facts, independent of
 * whether the LLM ran). `agree` is null for a NEUTRAL directional factor,
 * a non-directional prediction (FLAT/NO_TRADE), or an informational-only
 * factor (IV Rank) — never fabricated to look one-sided. */
export interface AiDirectionFactor {
  label: string; // "PCR" | "Max Pain" | "Regime" | "IV Rank"
  verdict: string; // "BULLISH" | "BEARISH" | "NEUTRAL" | "LOW" | "MID" | "HIGH"
  displayValue: string | null;
  agree: boolean | null;
}

/** Premium Forecast (analytical only — the type has no strategy field by
 * design; only the Decision Engine recommends). */
export interface AiPremiumForecast {
  expectedSpotOpen: number;
  spotSource: string; // PREOPEN_INDICATIVE | GAP_MODEL
  anchorStrike: number;
  anchorSource: string; // ATM_FROM_STRIKE_MASTER | ATM_DERIVED_FROM_PREOPEN | ATM_STALE_EVENING
  expectedCePremium: number;
  expectedPePremium: number;
  expectedCombinedPremium: number;
  referenceCombinedPremium: number | null;
  premiumChangePts: number | null;
  premiumChangePct: number | null;
  premiumOutlook: string; // EXPANSION | CONTRACTION | NEUTRAL
  forecastConfidence: number;
  drivers: Record<string, number | string | null>;
  confidenceComponents: Record<string, unknown>;
  dataFlags: string[];
  paramsVersion: string;
}

export interface AiDecisionFactor {
  label: string;
  verdict: string;
  displayValue: string | null;
  contribution: number;
}

export interface AiRiskFactor {
  label: string;
  severity: string;
  detail: string;
}

export interface AiStrategyScoreRow {
  strategy: string;
  display: string;
  total: number;
  dirFit: number;
  premFit: number;
  agreementTerm: number;
  riskPenalty: number;
}

/** Final Recommendation — presentation model; `audit` embeds the full
 * DecisionScore so every displayed number traces to its calculation. */
export interface AiDecision {
  strategy: string;
  strategyDisplay: string; // the ONLY name the panel renders (friendly form)
  decisionConfidence: number;
  confidenceBand: string; // HIGH | MEDIUM | LOW
  derivedFrom: {
    marketAnalysisConfidence: number;
    premiumForecastConfidence: number;
    modelAgreement: string;
    riskAssessment: string;
    strategySuitability: string;
  };
  agreementLevel: string;
  scores: AiStrategyScoreRow[];
  decisionFactors: AiDecisionFactor[];
  riskFactors: AiRiskFactor[];
  reason: string;
  audit: Record<string, unknown>;
  paramsVersion: string;
}

export interface AiPrediction {
  id: number;
  tradingDate: string;
  indexName: string;
  phase: number;
  runSeq: number;
  triggerType: string;
  status: string; // CREATED | READY | SUPERSEDED | EVALUATED | ARCHIVED | FAILED
  isLatest: boolean;
  direction: string; // UP | DOWN | FLAT | NO_TRADE
  confidenceRaw: number | null;
  confidenceCalibrated: number | null;
  calibrationSource: string | null; // UNCALIBRATED | CALIBRATED
  strategyRec: string | null;
  strikesJson: AiStrikeCandidate[] | null;
  entryWindow: string | null;
  riskJson: Record<string, unknown> | null;
  reasoning: string | null;
  evidenceJson: AiEvidenceClaim[] | null;
  factorsJson: AiDirectionFactor[] | null;
  premiumForecast: AiPremiumForecast | null;
  decision: AiDecision | null;
  degraded: boolean;
  lateOpenMode: boolean;
  llmDisagreement: boolean;
  model: string | null;
  promptVersion: string | null;
  latencyMs: number | null;
  createdAt: string | null;
  actualOpenDirection?: string | null;
  actualOpenMovePct?: number | null;
  actualDayDirection?: string | null;
  actualDayMovePct?: number | null;
  directionHit?: number | null;
  brier?: number | null;
  evaluatedAt?: string | null;
}

export interface AiAgreementSlot {
  label: string;
  role: string;
  aiStrike: number;
  masterStrike: number | null;
  agrees: boolean;
}

export interface AiAgreement {
  available: boolean;
  reason: string | null;
  slots: AiAgreementSlot[];
  masterSource?: string;
  aiRecommendedLabels?: string[];
}

export interface AiPackMeta {
  revision: number;
  schemaVersion: string;
  status: string;
  checksum: string;
  createdAt: string;
  atmStrike: number;
}

export interface AiTodayResponse {
  status: string;
  data: {
    tradingDate: string;
    index: string;
    predictions: { phase1: AiPrediction | null; phase2: AiPrediction | null };
    packMeta: AiPackMeta | null;
    agreement: AiAgreement;
  };
}

export interface AiPredictionsResponse {
  status: string;
  data: { predictions: AiPrediction[]; page: number; pageSize: number; total: number };
}

export interface AiRunLogRow {
  job: string;
  status: string;
  error: string | null;
  duration_ms?: number | null;
  created_at?: string;
}

export interface AiStatusResponse {
  status: string;
  data: {
    masterEnabled: boolean;
    indices: string[];
    llmProvider?: string;
    llmReady?: boolean;
    llmCredential?: AiCredentialStatus;
    llmReadyReason?: string | null;
    circuitBreaker: {
      consecutiveFailures: number;
      open: boolean;
      openedAt: string | null;
      lastReason: string | null;
    };
    scheduler: Record<string, unknown>;
    recentRunLog: AiRunLogRow[];
    rulesVersion: string;
    promptVersions: Record<string, string>;
  };
}

export function getAiToday(index: string) {
  return getJson<AiTodayResponse>(`/api/v1/ai-intel/today?index=${encodeURIComponent(index)}`);
}

export function getAiPredictions(index: string, page = 1, pageSize = 20) {
  return getJson<AiPredictionsResponse>(
    `/api/v1/ai-intel/predictions?index=${encodeURIComponent(index)}&page=${page}&page_size=${pageSize}`,
  );
}

export interface AiCredentialStatus {
  provider: string;
  configured: boolean;
  source: "STORE" | "ENV" | "NONE";
  /** Masked hint only — the server never returns a raw secret. */
  masked: string | null;
}

export interface AiCredentialsResponse {
  status: string;
  data: {
    selectedProvider: string;
    selectedProviderConfigured: boolean;
    providers: AiCredentialStatus[];
  };
}

export function getAiCredentials() {
  return getJson<AiCredentialsResponse>(`/api/v1/ai-intel/credentials`);
}

/** Send a secret to the server. It is stored server-side and never echoed
 *  back — the response carries only masked status. */
export function putAiCredential(provider: string, value: string) {
  return putJson(`/api/v1/ai-intel/credentials/${encodeURIComponent(provider)}`, { value });
}

export function deleteAiCredential(provider: string) {
  return del(`/api/v1/ai-intel/credentials/${encodeURIComponent(provider)}`);
}

export function getAiStatus() {
  return getJson<AiStatusResponse>(`/api/v1/ai-intel/status`);
}

/** Manual re-run trigger. Rate-limited server-side (1/min/phase/index) — the
 * backend returns 429 past the limit; components surface that, they never
 * pre-empt it client-side. */
export function triggerAiRun(phase: string, index: string) {
  return postJson(`/api/v1/ai-intel/run/${phase}`, { index });
}

// ── PR-13: timeline + scoreboard ─────────────────────────────────────────────

export interface AiTimelineRow {
  id: number;
  ts: string;
  predictionId: number | null;
  kind: string; // READY | SUPERSEDED | VERDICT | EVENT_TRIGGER | RESCORE_15M
  direction: string | null;
  confidenceCalibrated: number | null;
  indexPrice: number | null;
  drivers: Record<string, unknown> | null;
}

export interface AiTimelineResponse {
  status: string;
  data: { tradingDate: string; index: string; timeline: AiTimelineRow[] };
}

export interface AiCalibrationBin {
  binLo: number;
  binHi: number;
  n: number;
  avgPredicted: number | null;
  hitRate: number | null;
}

export interface AiCalibrationReport {
  source: string; // UNCALIBRATED | BINNED | ISOTONIC
  n: number;
  bins: AiCalibrationBin[];
  brier: number | null;
}

export interface AiHitRateWindow {
  n: number;
  hitRate: number | null;
}

export interface AiTradeLinkPnl {
  n: number;
  totalPnl: number | null;
}

export interface AiWindowAdoptionGate {
  eligible: boolean;
  sessionsAvailable: number;
  sessionsRequired: number;
  reason: string | null;
  criterionA: Record<string, unknown> | null;
  criterionB: Record<string, unknown> | null;
}

export interface AiScoreboardResponse {
  status: string;
  data: {
    index: string;
    calibration: AiCalibrationReport;
    hitRates: { "7d": AiHitRateWindow; "30d": AiHitRateWindow; "90d": AiHitRateWindow };
    tradeLinkPnl: { FOLLOWED: AiTradeLinkPnl; DIVERGED: AiTradeLinkPnl; UNRELATED: AiTradeLinkPnl };
    windowAdoptionGate: AiWindowAdoptionGate;
    baselineTimingSegmentation: null;
  };
}

export function getAiTimeline(index: string, date?: string) {
  const qs = new URLSearchParams({ index });
  if (date) qs.set("date", date);
  return getJson<AiTimelineResponse>(`/api/v1/ai-intel/timeline?${qs.toString()}`);
}

export function getAiScoreboard(index: string) {
  return getJson<AiScoreboardResponse>(`/api/v1/ai-intel/scoreboard?index=${encodeURIComponent(index)}`);
}
