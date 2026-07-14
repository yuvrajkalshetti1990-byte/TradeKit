/** History domain API surface (UI_ARCHITECTURE §2/§4): closed trades, charts, backtest. */
import { getRaw, postJson } from "./http";

export const getStrategyHistoryRaw = () => getRaw("/api/v1/strategy/history");

export const getChartDataRaw = (index: string, label: string, bars: number) =>
  getRaw(
    `/api/v1/strategy/chart-data?index=${encodeURIComponent(index)}&label=${encodeURIComponent(label)}&bars=${bars}`,
  );

export const backtestReplay = (body: unknown) => postJson("/api/v1/backtest/replay", body);
export const backtestWeeklyReplay = (body: unknown) => postJson("/api/v1/backtest/weekly-replay", body);
