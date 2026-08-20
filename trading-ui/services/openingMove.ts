/**
 * Opening Move Strike — types + fetchers (advisory-only, /api/v1/opening-move/*).
 *
 * P10/P15 everywhere in these types are MODEL ESTIMATES, not calibrated
 * probabilities (probabilityBasis: "MODEL_UNCALIBRATED") — the UI labels them
 * as such until realized 1-minute hit rates validate them (the /scorecard).
 * The two rankings (MAX MOVEMENT / RISK-ADJUSTED) are independent; no method
 * is presented as better — that decision is made from scorecard data.
 */

import { getJson, postJson } from "./http";

export interface OpeningMoveCandidate {
  label: string;
  strike: number;
  symbol: string | null;
  premiumOpenEst: number | null;
  /** The previous session's premium — the sensitivity baseline. */
  baselinePremium?: number | null;
  delta?: number;
  gamma?: number;
  theta?: number;
  vega?: number;
  iv?: number;
  oi?: number | null;
  oiChange?: number | null;
  volume?: number | null;
  bid?: number | null;
  ask?: number | null;
  spreadPts?: number;
  spreadSource?: "QUOTED" | "ESTIMATED";
  intrinsicValue?: number | null;
  extrinsicValue?: number | null;
  distanceFromSpot?: number | null;
  distanceFromAtm?: number | null;
  moneyness?: string;
  greeksSource?: string;
  baselineCategory?: string;
  expMfePts?: number;
  expMaePts?: number;
  p10?: number;
  p15?: number;
  scoreMax?: number;
  scoreRisk?: number;
  rankMax: number | null;
  rankRisk: number | null;
  viable: boolean;
  flags: string[];
}

export interface OpeningMovePrediction {
  tradingDate: string;
  index: string;
  status: "TRADE" | "NO_TRADE" | "SKIPPED_LATE" | "ERROR";
  noTradeReason: string | null;
  triggerType: string;
  direction: string | null;
  confidence: number | null;
  optionSide: "CE" | "PE" | null;
  spotRef: number | null;
  spotSource: string | null;
  prevClose: number | null;
  gapPts: number | null;
  atmIvPct: number | null;
  ivSource: string | null;
  sigma1mPts: number | null;
  mu1mPts: number | null;
  expectedMove1mPts: number | null;
  moveFlags?: string[];
  maxMoveWinner: string | null;
  riskAdjWinner: string | null;
  probabilityBasis: string;
  candidates: OpeningMoveCandidate[];
  paramsVersion?: string;
  flags?: string[];
  error?: string | null;
  createdAt?: string;
  updatedAt?: string;
  // Pre-market NIFTY context (today, before the freeze).
  gapPct?: number | null;
  support?: number | null;
  resistance?: number | null;
  invalidationLevel?: number | null;
  expectedMovePts?: number | null;
  // Where the option sensitivities came from, and the 09:13 audit trail.
  baselineSource?: string | null;
  chainFreshness?: string | null;
  chainUsedAsLive?: boolean;
  informationSet?: OpeningMoveInformationSet;
}

/** The auditable 09:13 information boundary: every input the prediction
 *  consumed, with its source and the instant the value was true at. */
export interface OpeningMoveInformationSet {
  freezeAt: string;
  inputs: {
    name: string;
    value: unknown;
    source: string;
    asOf: string | null;
    category: "PREMARKET_TODAY" | "PREV_SESSION" | "DERIVED" | string;
    accepted: boolean;
    stamped: boolean;
    note: string | null;
  }[];
  boundaryViolations: string[];
  unstampedInputs: string[];
  sourcesUsed: string[];
}

export interface OpeningMoveOutcome {
  tradingDate: string;
  index: string;
  label: string;
  optionType: "CE" | "PE";
  symbol: string;
  horizonS: number;
  openPremium: number | null;
  premiumAt: number | null;
  movePts: number | null;
  mfePts: number | null;
  maePts: number | null;
  hit10: boolean;
  hit15: boolean;
  tt10S: number | null;
  tt15S: number | null;
  samples: number | null;
  captureSource: "SAMPLER_1S" | "CANDLES_FALLBACK";
}

export interface OpeningMoveTodayResponse {
  status: string;
  data: {
    tradingDate: string;
    index: string;
    prediction: OpeningMovePrediction | null;
    outcomes: OpeningMoveOutcome[];
    outcomeSessions: number;
    observationSessions: number;
    observationMode: boolean;
  };
}

export interface OpeningMoveMethodScore {
  method: "MAX_MOVEMENT" | "RISK_ADJUSTED";
  sessions: number;
  hit10Count: number;
  hit15Count: number;
  hit10Rate: number | null;
  hit15Rate: number | null;
  avgMovePts: number | null;
  avgMfePts: number | null;
  avgMaePts: number | null;
  avgPredictedP10: number | null;
  avgPredictedP15: number | null;
}

export interface OpeningMoveScorecardResponse {
  status: string;
  data: {
    index: string;
    methods: OpeningMoveMethodScore[];
    outcomeSessions: number;
    observationSessions: number;
    observationMode: boolean;
    probabilityBasis: string;
    /** Only this capture path is scored — the 1s sampler and the 1-min-candle
     *  fallback do not define a "hit" the same way, so mixing them would bias
     *  hit rates by capture method rather than by ranking method. */
    scoredCaptureSource: string;
    /** Sessions captured by the candle fallback and therefore NOT scored. */
    excludedFallbackSessions: number;
  };
}

export interface OpeningMoveHistoryResponse {
  status: string;
  data: {
    rows: OpeningMovePrediction[];
    page: number;
    pageSize: number;
    total: number;
  };
}

export function getOpeningMoveToday(index: string) {
  return getJson<OpeningMoveTodayResponse>(
    `/api/v1/opening-move/today?index=${encodeURIComponent(index)}`,
  );
}

export function getOpeningMoveScorecard(index: string) {
  return getJson<OpeningMoveScorecardResponse>(
    `/api/v1/opening-move/scorecard?index=${encodeURIComponent(index)}`,
  );
}

export function getOpeningMoveHistory(index: string, page = 1, pageSize = 20) {
  return getJson<OpeningMoveHistoryResponse>(
    `/api/v1/opening-move/history?index=${encodeURIComponent(index)}&page=${page}&pageSize=${pageSize}`,
  );
}

/** Manual re-run. Rate-limited server-side (1/min/index); 429 is surfaced,
 * never pre-empted client-side. */
export function postOpeningMoveRun(index: string) {
  return postJson(`/api/v1/opening-move/run?index=${encodeURIComponent(index)}`, {});
}
