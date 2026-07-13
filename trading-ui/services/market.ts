/** Market domain API surface (UI_ARCHITECTURE §2/§4). Called only by MarketProvider. */
import { getJson } from "./http";

/** Raw `/table-snapshot` envelope. Consumers own their own row mapping. */
export interface TableSnapshotResponse {
  status?: string;
  data?: Record<string, unknown>;
  last_session_date?: string | null;
  [k: string]: unknown;
}

export interface MarketDataHealthResponse {
  data?: { tickFeed?: unknown; ws?: unknown; marketCalendar?: unknown; [k: string]: unknown };
  detail?: string;
  [k: string]: unknown;
}

export interface IndexQuotesResponse {
  data?: { quotes?: Record<string, unknown> };
  [k: string]: unknown;
}

export function getTableSnapshot(index: string) {
  return getJson<TableSnapshotResponse>(
    `/api/v1/strategy/table-snapshot?index=${encodeURIComponent(index)}`,
  );
}

export function getMarketDataHealth(index: string) {
  return getJson<MarketDataHealthResponse>(
    `/api/v1/market-data/health?index=${encodeURIComponent(index)}`,
  );
}

/** `indexes` omitted → backend returns all (nifty, banknifty, vix). */
export function getIndexQuotes(indexes?: string) {
  const q = indexes ? `?indexes=${encodeURIComponent(indexes)}` : "";
  return getJson<IndexQuotesResponse>(`/api/v1/market/index-quotes${q}`);
}
