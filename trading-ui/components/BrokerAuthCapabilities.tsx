'use client';

/**
 * LIVE-17 — Broker Authentication capability panel.
 *
 * Replaces the binary "Broker Connected ✓" with a capability breakdown sourced
 * from the SINGLE Broker Capability Authority (`/auth/status` → `brokerCapabilities`).
 * A valid login session alone can NEVER read as ready: production proved
 * /user/profile can return 200 while the protected trading endpoints return 403.
 * This panel shows each capability and its HTTP code, and states plainly when
 * LIVE execution is blocked. It never claims LIVE is ready when the trading APIs
 * are unavailable — it renders exactly the authority's verdict.
 */

import { useEffect, useState } from 'react';

type Capability = {
  status: 'OK' | 'FAILED' | string;
  httpCode: number | null;
  error: string | null;
  timestamp: string | null;
};

type BrokerCapabilities = {
  broker: string;
  capabilities: {
    loginSession: Capability;
    orderBook: Capability;
    tradeBook: Capability;
    positions: Capability;
  };
  loginOk: boolean;
  tradingOk: boolean;
  liveReady: boolean;
  checkedAt: string;
};

const ROWS: { key: keyof BrokerCapabilities['capabilities']; label: string }[] = [
  { key: 'loginSession', label: 'Login Session' },
  { key: 'orderBook', label: 'OrderBook Access' },
  { key: 'tradeBook', label: 'TradeBook Access' },
  { key: 'positions', label: 'Positions Access' },
];

function Row({ label, cap }: { label: string; cap?: Capability }) {
  const ok = cap?.status === 'OK';
  const code = cap?.httpCode != null ? `HTTP ${cap.httpCode}` : '';
  const detail = ok ? code : [code, cap?.error].filter(Boolean).join(' ');
  return (
    <div className="flex items-center justify-between py-0.5">
      <span className="flex items-center gap-1.5">
        <span className={ok ? 'text-green-400' : 'text-red-400'}>{ok ? '✓' : '✗'}</span>
        <span className="text-gray-200">{label}</span>
      </span>
      <span className={ok ? 'text-gray-400 text-[11px]' : 'text-red-300 text-[11px]'}>
        {detail || (cap ? '' : '—')}
      </span>
    </div>
  );
}

export default function BrokerAuthCapabilities({ pollMs = 5000 }: { pollMs?: number }) {
  const [caps, setCaps] = useState<BrokerCapabilities | null>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const res = await fetch('/auth/status');
        const json = await res.json();
        if (alive) {
          setCaps(json.brokerCapabilities ?? null);
          setLoaded(true);
        }
      } catch {
        if (alive) setLoaded(true);
      }
    };
    load();
    const id = setInterval(load, pollMs);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [pollMs]);

  const blocked = !caps?.liveReady;

  return (
    <div className="bg-gray-900/40 border border-gray-700 rounded-md p-3 text-xs">
      <h4 className="text-sm font-semibold mb-2">Broker Authentication</h4>
      {!loaded && <div className="text-gray-500">Loading…</div>}
      {loaded && !caps && (
        <div className="text-gray-500">No capability data (broker not configured).</div>
      )}
      {caps && (
        <>
          <div className="space-y-0.5">
            {ROWS.map((r) => (
              <Row key={r.key} label={r.label} cap={caps.capabilities?.[r.key]} />
            ))}
          </div>
          <div
            className={`mt-2 pt-2 border-t border-gray-700 font-semibold ${
              blocked ? 'text-red-300' : 'text-green-300'
            }`}
          >
            {blocked ? 'LIVE execution blocked' : 'LIVE trading capabilities authorized'}
          </div>
        </>
      )}
    </div>
  );
}
