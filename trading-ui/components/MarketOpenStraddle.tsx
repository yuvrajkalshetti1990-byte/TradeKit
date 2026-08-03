'use client';

/**
 * MarketOpenStraddle — daily ledger of the 09:15 ATM short-straddle actuals
 * (gap, entry premium, 1-min & 3-min P&L) side-by-side with a snapshot of the
 * AI Decision Engine's factors/prediction for the same day. Answers, day by day:
 * what did the AI call, and how did the market actually react?
 *
 * PURE RENDERER of backend truth (Architecture Law #1): every value comes from
 * GET /api/v1/backtest/straddle-report. AI columns are `—` for any index the AI
 * engine did not run (everything but NIFTY today) — never fabricated.
 */
import React, { useState } from 'react';
import { usePolling } from '@/hooks/usePolling';
import { IndexSelector } from '@/components/ui/IndexSelector';
import {
  getStraddleReport,
  generateStraddleReport,
  type StraddleGenerateResponse,
  type StraddleReportRow,
  type StraddleAiFactor,
} from '@/services/straddleReport';

const REFRESH_MS = 60_000; // daily data — a slow refresh is plenty

function pnlColor(v: number | null): string {
  if (v === null || v === undefined) return 'var(--text-lo)';
  return v >= 0 ? 'var(--bull)' : 'var(--bear)';
}

function fmtMoney(v: number | null): string {
  if (v === null || v === undefined) return '—';
  return `${v >= 0 ? '+' : ''}₹${v.toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
}

function fmtNum(v: number | null, dp = 2): string {
  if (v === null || v === undefined) return '—';
  return v.toLocaleString('en-IN', { minimumFractionDigits: dp, maximumFractionDigits: dp });
}

const DIR_GLYPH: Record<string, string> = { UP: '▲', DOWN: '▼', FLAT: '▬', NO_TRADE: '—' };
function dirColor(dir: string | null): string {
  if (dir === 'UP') return 'var(--bull)';
  if (dir === 'DOWN') return 'var(--bear)';
  if (dir === 'FLAT') return 'var(--amber)';
  return 'var(--text-mid)';
}

function verdictColor(verdict: string | null): string {
  const v = (verdict || '').toUpperCase();
  if (v === 'BULLISH' || v === 'HIGH' || v === 'EXPANSION') return 'var(--bull)';
  if (v === 'BEARISH' || v === 'LOW' || v === 'CONTRACTION') return 'var(--bear)';
  return 'var(--amber)';
}

/** One factor cell: displayValue colored by verdict, with an agree/conflict glyph. */
function FactorCell({ factor }: { factor: StraddleAiFactor | undefined }) {
  if (!factor) return <td style={cellStyle('center')}>—</td>;
  const glyph = factor.agree === true ? '✓' : factor.agree === false ? '✗' : 'ⓘ';
  const glyphColor =
    factor.agree === true ? 'var(--bull)' : factor.agree === false ? 'var(--bear)' : 'var(--text-mid)';
  return (
    <td style={cellStyle('center')}>
      <span style={{ color: glyphColor, marginRight: 4 }}>{glyph}</span>
      <span style={{ color: verdictColor(factor.verdict) }}>{factor.displayValue ?? '—'}</span>
    </td>
  );
}

function cellStyle(align: 'left' | 'right' | 'center'): React.CSSProperties {
  return {
    padding: '6px 10px',
    textAlign: align,
    borderBottom: '1px solid var(--line-soft)',
    fontSize: 12,
    whiteSpace: 'nowrap',
    fontVariantNumeric: 'tabular-nums',
  };
}

function findFactor(row: StraddleReportRow, label: string): StraddleAiFactor | undefined {
  return (row.aiFactors ?? []).find((f) => f.label === label);
}

// F&O stocks supported by the report (fast-follow list — each entry needs its
// lot_size/step verified against a live Fyers option chain before being added
// to app/services/straddle_report_service.py::INSTRUMENTS on the backend).
const FNO_STOCKS = [{ symbol: 'BAJFINANCE', label: 'Bajaj Finance' }] as const;

export default function MarketOpenStraddle() {
  const [mode, setMode] = useState<'index' | 'stock'>('index');
  const [index, setIndex] = useState<string>('NIFTY');
  const [stock, setStock] = useState<string>(FNO_STOCKS[0].symbol);
  const [rows, setRows] = useState<StraddleReportRow[]>([]);
  const [loaded, setLoaded] = useState(false);
  // Manual generate — the 09:20 scheduler hook can only write rows if Fyers
  // `history` is up at that minute, and it is not always (2026-08-03: no_data for
  // every symbol until 10:42). The scheduler now retries itself; this is the
  // operator-triggered path for "give me today's data now".
  const [generating, setGenerating] = useState(false);
  const [genMsg, setGenMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const symbol = mode === 'index' ? index : stock;

  // Named so the generate handler can refetch immediately instead of waiting out
  // the 60s poll. `nonce` re-runs the poll effect after a successful generate.
  const [nonce, setNonce] = useState(0);

  usePolling(
    async (isCancelled) => {
      const res = await getStraddleReport(symbol, 30);
      if (isCancelled()) return;
      setRows(res?.rows ?? []);
      setLoaded(true);
    },
    REFRESH_MS,
    { deps: [symbol, nonce] },
  );

  const handleGenerate = async () => {
    if (generating) return;
    setGenerating(true);
    setGenMsg(null);
    try {
      const res = await generateStraddleReport();          // today (IST), backend-resolved
      const json = (await res.json()) as StraddleGenerateResponse;
      const wrote = (json.written?.length ?? 0) > 0;
      setGenMsg({
        ok: wrote,
        text: json.message
          ?? (wrote ? `Wrote ${json.written?.join(', ')}` : 'No data returned by Fyers.'),
      });
      if (wrote) setNonce((n) => n + 1);                    // refetch the table
    } catch (e) {
      setGenMsg({ ok: false, text: `Request failed: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setGenerating(false);
    }
  };

  const th = 'tk-th';

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-start', gap: 8 }}>
        <div className="seg-dark">
          <button
            onClick={() => setMode('index')}
            className="px-3 py-1 text-sm font-medium rounded-md transition-colors"
            style={mode === 'index' ? { background: 'var(--accent)', color: '#fff' } : { color: 'var(--text-mid)' }}
          >
            Index
          </button>
          <button
            onClick={() => setMode('stock')}
            className="px-3 py-1 text-sm font-medium rounded-md transition-colors"
            style={mode === 'stock' ? { background: 'var(--accent)', color: '#fff' } : { color: 'var(--text-mid)' }}
          >
            F&O Stocks
          </button>
        </div>
        {/* Fetch today — writes rows for ALL tracked instruments in one call, so it
            is deliberately not scoped to the selected symbol. Backend upserts, so
            pressing it twice is harmless. */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <button
            onClick={handleGenerate}
            disabled={generating}
            className="ghostbtn"
            title="Fetch today's 09:15 straddle actuals from Fyers and write the ledger row for every tracked instrument. Safe to re-run — it upserts, never duplicates, and never touches strategy state or places orders."
          >
            {generating ? '⏳ Fetching…' : '⟳ Fetch today'}
          </button>
          {genMsg && (
            <span
              style={{
                fontSize: 11,
                color: genMsg.ok ? 'var(--bull)' : 'var(--amber)',
                maxWidth: 520,
              }}
            >
              {genMsg.ok ? '✓ ' : '⚠ '}{genMsg.text}
            </span>
          )}
        </div>

        {mode === 'index' ? (
          <IndexSelector value={index} onChange={setIndex} />
        ) : (
          <div className="seg-dark">
            {FNO_STOCKS.map((s) => (
              <button
                key={s.symbol}
                onClick={() => setStock(s.symbol)}
                className="px-3 py-1 text-sm font-medium rounded-md transition-colors"
                style={stock === s.symbol ? { background: 'var(--accent)', color: '#fff' } : { color: 'var(--text-mid)' }}
              >
                {s.label}
              </button>
            ))}
          </div>
        )}
      </div>
      <div>
        <div style={{ fontSize: 15, fontWeight: 700, color: 'var(--text-hi)' }}>
          Market-Open Straddle · AI vs Reality
        </div>
        <div style={{ fontSize: 11, color: 'var(--text-lo)' }}>
          09:15 ATM short straddle — what the AI predicted vs how the market reacted. AI factors are NIFTY-only.
        </div>
      </div>

      <div className="tk-table-wrap" style={{ overflowX: 'auto' }}>
        <table style={{ borderCollapse: 'collapse', width: '100%', minWidth: 1520 }}>
          <thead>
            <tr>
              <th className={th} style={cellStyle('left')}>Date</th>
              <th className={th} style={cellStyle('right')}>Gap</th>
              <th className={th} style={cellStyle('right')}>Spot Open</th>
              <th className={th} style={cellStyle('right')}>ATM</th>
              <th className={th} style={cellStyle('right')}>Y.CE Close</th>
              <th className={th} style={cellStyle('right')}>Y.PE Close</th>
              <th className={th} style={cellStyle('right')}>Y.Close (Total)</th>
              <th className={th} style={cellStyle('right')}>T.CE Open</th>
              <th className={th} style={cellStyle('right')}>T.PE Open</th>
              <th className={th} style={cellStyle('right')}>Entry</th>
              <th className={th} style={cellStyle('right')}>1m P&L</th>
              <th className={th} style={cellStyle('right')}>3m P&L</th>
              <th className={th} style={cellStyle('center')}>AI Dir</th>
              <th className={th} style={cellStyle('right')}>Conf</th>
              <th className={th} style={cellStyle('center')}>PCR</th>
              <th className={th} style={cellStyle('center')}>Max Pain</th>
              <th className={th} style={cellStyle('center')}>Regime</th>
              <th className={th} style={cellStyle('center')}>IV Rank</th>
              <th className={th} style={cellStyle('center')}>Prem. Outlook</th>
              <th className={th} style={cellStyle('center')}>Strategy</th>
              <th className={th} style={cellStyle('center')}>Dir Hit</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={`${r.tradingDate}-${r.indexName}`} className="tk-tr">
                <td style={cellStyle('left')}>{r.tradingDate}</td>
                <td style={{ ...cellStyle('right'), color: pnlColor(r.gapPts) }}>{fmtNum(r.gapPts)}</td>
                <td style={cellStyle('right')}>{fmtNum(r.spotOpen)}</td>
                <td style={cellStyle('right')}>{r.atmStrike ?? '—'}</td>
                <td style={cellStyle('right')}>{fmtNum(r.yCeClose)}</td>
                <td style={cellStyle('right')}>{fmtNum(r.yPeClose)}</td>
                <td style={cellStyle('right')}>{fmtNum(r.yTotal)}</td>
                <td style={cellStyle('right')}>{fmtNum(r.tCeOpen)}</td>
                <td style={cellStyle('right')}>{fmtNum(r.tPeOpen)}</td>
                <td style={{ ...cellStyle('right'), fontWeight: 700 }}>{fmtNum(r.entryTotal)}</td>
                <td style={{ ...cellStyle('right'), color: pnlColor(r.pnl1m), fontWeight: 600 }}>{fmtMoney(r.pnl1m)}</td>
                <td style={{ ...cellStyle('right'), color: pnlColor(r.pnl3m), fontWeight: 600 }}>{fmtMoney(r.pnl3m)}</td>
                <td style={{ ...cellStyle('center'), color: dirColor(r.aiDirection) }}>
                  {r.aiDirection ? `${DIR_GLYPH[r.aiDirection] ?? ''} ${r.aiDirection}` : '—'}
                </td>
                <td style={cellStyle('right')}>
                  {r.aiConfidence != null ? `${Math.round(r.aiConfidence * 100)}%` : '—'}
                </td>
                <FactorCell factor={findFactor(r, 'PCR')} />
                <FactorCell factor={findFactor(r, 'Max Pain')} />
                <FactorCell factor={findFactor(r, 'Regime')} />
                <FactorCell factor={findFactor(r, 'IV Rank')} />
                <td style={{ ...cellStyle('center'), color: verdictColor(r.aiPremiumOutlook) }}>
                  {r.aiPremiumOutlook ?? '—'}
                </td>
                <td style={cellStyle('center')}>
                  {r.aiStrategyRec ? (
                    <span className="tk-pill tk-pill-dim">{r.aiStrategyRec}</span>
                  ) : '—'}
                </td>
                <td style={cellStyle('center')}>
                  {r.directionHit === 1 ? (
                    <span style={{ color: 'var(--bull)' }}>✓ HIT</span>
                  ) : r.directionHit === 0 ? (
                    <span style={{ color: 'var(--bear)' }}>✗ MISS</span>
                  ) : '—'}
                </td>
              </tr>
            ))}
            {loaded && rows.length === 0 && (
              <tr>
                <td colSpan={21} style={{ ...cellStyle('center'), color: 'var(--text-lo)', padding: '24px 10px' }}>
                  No straddle reports yet for {symbol}. Rows are generated at 09:20 IST each market day
                  (or via <code>scripts/daily_straddle_report.py</code>).
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
