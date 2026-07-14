/** Strategy domain API surface (UI_ARCHITECTURE §2/§4). Called only by StrategyProvider. */
import { getJson, postJson } from "./http";

export interface StrategyStatusResponse {
  status?: string;
  data?: Record<string, unknown>;
  [k: string]: unknown;
}

export interface MtmSummaryResponse {
  status?: string;
  data?: Record<string, unknown>;
  [k: string]: unknown;
}

export interface StrategyTradesResponse {
  status?: string;
  data?: { trades?: unknown[] };
  [k: string]: unknown;
}

export interface ManualTradesResponse {
  status?: string;
  data?: { trades?: unknown[]; closed_trades?: unknown[] };
  [k: string]: unknown;
}

export function getStrategyStatus(index: string) {
  return getJson<StrategyStatusResponse>(
    `/api/v1/strategy/status?index=${encodeURIComponent(index)}`,
  );
}

export function getMtmSummary(index: string) {
  return getJson<MtmSummaryResponse>(
    `/api/v1/mtm/summary?index=${encodeURIComponent(index)}`,
  );
}

export function getStrategyTrades(index: string) {
  return getJson<StrategyTradesResponse>(
    `/api/v1/strategy/trades?index=${encodeURIComponent(index)}`,
  );
}

export function getManualTrades(index: string) {
  return getJson<ManualTradesResponse>(
    `/api/v1/manual-trades?index=${encodeURIComponent(index)}`,
  );
}

/** Mutations — PAPER-safe; the backend owns every execution decision. */
export function bookTrade(tradeId: string | number, index: string) {
  return postJson(`/api/v1/strategy/trades/${tradeId}/book`, { index });
}
