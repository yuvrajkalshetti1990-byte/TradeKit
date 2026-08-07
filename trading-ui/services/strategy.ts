/** Strategy domain API surface (UI_ARCHITECTURE §2/§4). Called only by StrategyProvider. */
import { del, getJson, getRaw, postJson, putJson } from "./http";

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

/* ── Raw operations (Phase 4) ─────────────────────────────────────────────
 * Named per operation; return the raw Response so call sites keep their
 * existing ok/json handling byte-identical. URL + method ownership lives here.
 */

export const getStrategyConfigRaw = (index: string) =>
  getRaw(`/api/v1/strategy/config?index=${encodeURIComponent(index)}`);

export const saveStrategyConfig = (body: unknown) =>
  putJson("/api/v1/strategy/config", body);

export const getStrategyStatusRaw = (index: string) =>
  getRaw(`/api/v1/strategy/status?index=${encodeURIComponent(index)}`);

export const getStrategyTradesRaw = (index: string) =>
  getRaw(`/api/v1/strategy/trades?index=${encodeURIComponent(index)}`);

/** action: "start" | "stop" — the engine control boundary. */
export const engineAction = (action: string, body?: unknown) =>
  postJson(`/api/v1/strategy/${action}`, body);

export const startEngine = (body?: unknown) => postJson("/api/v1/strategy/start", body);
export const stopEngine = (body?: unknown) => postJson("/api/v1/strategy/stop", body);

// Flattens open positions WITHOUT stopping the engine. scope: "ALL" (strategy +
// manual/QTP) or "STRATEGY". In LIVE this submits real broker exit orders.
export const squareOffAll = (body: { index: string; scope: string }) =>
  postJson("/api/v1/strategy/square-off-all", body);

export const saveMtmConfig = (body: unknown) => postJson("/api/v1/mtm/config", body);

export const resetMtm = (index: string, scope: string) =>
  postJson(`/api/v1/mtm/reset?index=${encodeURIComponent(index)}&scope=${encodeURIComponent(scope)}`);

export const manualTradeEntry = (body: unknown) => postJson("/api/v1/manual-trades/entry", body);
export const manualTradeExit = (body: unknown) => postJson("/api/v1/manual-trades/exit", body);

export const getManualTradesRaw = (index: string) =>
  getRaw(`/api/v1/manual-trades?index=${encodeURIComponent(index)}`);

export const getRiskControlsRaw = (tradeId: string) =>
  getRaw(`/api/v1/strategy/trades/${tradeId}/risk-controls`);

export const saveRiskControls = (tradeId: string, body: unknown) =>
  putJson(`/api/v1/strategy/trades/${tradeId}/risk-controls`, body);

export const deleteRiskControls = (tradeId: string) =>
  del(`/api/v1/strategy/trades/${tradeId}/risk-controls`);

export const getBrokerExpiriesRaw = (index: string) =>
  getRaw(`/api/v1/broker/expiries?index=${encodeURIComponent(index)}`);

export const autoStrikesPreviewRaw = (queryString: string) =>
  getRaw(`/api/v1/strategy/auto-strikes/preview?${queryString}`);
