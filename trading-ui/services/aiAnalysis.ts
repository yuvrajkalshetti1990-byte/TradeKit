/**
 * AI-Analysis (preview) API surface.
 *
 * Relative URLs, deliberately: the previous components fetched
 * `http://localhost:8000/...` directly, which breaks on the production server
 * (nginx proxies `/api/` to the backend; port 8000 is firewalled). Moving URL
 * ownership here fixes that.
 */
import { getRaw, postJson } from "./http";

export const getAiStatusRaw = () => getRaw("/api/v1/ai-analysis/status");
export const aiConnect = () => postJson("/api/v1/ai-analysis/connect");
export const getAiAnalysisRaw = (symbol: string, interval: string) =>
  getRaw(`/api/v1/ai-analysis/analysis?symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}`);
