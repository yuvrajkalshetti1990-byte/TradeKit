'use client'

import React, { useState, useEffect } from 'react';

// LIVE Risk Limits — the single persisted authority (GET/PUT /api/v1/live/risk-config).
// These feed the LIVE-9A runtime enforcement gate and readiness. Max Lots Per Order is
// a safety ceiling only; the strategy lot dropdown remains the execution lot source.
const RiskLimitsSettings = () => {
  const [dailyMtmLimit, setDailyMtmLimit] = useState('');
  const [dailyLossLimit, setDailyLossLimit] = useState('');
  const [maxOpenOrders, setMaxOpenOrders] = useState('');
  const [maxLotsPerOrder, setMaxLotsPerOrder] = useState('');
  const [status, setStatus] = useState('');
  const [meta, setMeta] = useState<{ configured?: boolean | null; enforced?: boolean; updatedAt?: string | null; source?: string }>({});

  const load = async () => {
    try {
      const r = await fetch('/api/v1/live/risk-config');
      const j = await r.json();
      const v = j?.data?.values || {};
      if (v.dailyMtmLimit != null) setDailyMtmLimit(String(v.dailyMtmLimit));
      if (v.dailyLossLimit != null) setDailyLossLimit(String(v.dailyLossLimit));
      if (v.maxOpenLiveOrders != null) setMaxOpenOrders(String(v.maxOpenLiveOrders));
      if (v.maxLotsPerOrder != null) setMaxLotsPerOrder(String(v.maxLotsPerOrder));
      setMeta({ configured: j?.data?.configured, enforced: j?.data?.enforced });
    } catch {
      setStatus('Could not load risk config');
    }
  };

  useEffect(() => { load(); }, []);

  const save = async () => {
    setStatus('Saving…');
    try {
      const res = await fetch('/api/v1/live/risk-config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          values: {
            dailyMtmLimit, dailyLossLimit,
            maxOpenLiveOrders: maxOpenOrders, maxLotsPerOrder,
          },
          updatedBy: 'UI',
        }),
      });
      if (res.ok) {
        const j = await res.json();
        const at = j?.data?.saved?.updatedAt;
        setStatus(`Saved${at ? ' at ' + new Date(at).toLocaleTimeString() : ''}`);
        await load();
      } else {
        const j = await res.json().catch(() => ({}));
        setStatus(`Error: ${j?.detail || res.status}`);
      }
    } catch {
      setStatus('Error: network');
    }
  };

  const field = (label: string, value: string, set: (s: string) => void, placeholder: string, hint?: string) => (
    <div>
      <label className="block text-sm font-medium text-gray-300 mb-2">
        {label}{hint && <span className="text-xs text-gray-500"> {hint}</span>}
      </label>
      <input
        type="text"
        value={value}
        onChange={(e) => set(e.target.value)}
        className="w-full bg-gray-700 border border-gray-600 rounded-md px-3 py-2 text-gray-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
        placeholder={placeholder}
      />
    </div>
  );

  return (
    <div className="space-y-4">
      <h3 className="text-lg font-semibold text-white mb-1">⚠️ LIVE Risk Limits</h3>
      <p className="text-xs text-gray-400 mb-2">
        Enforced at the broker submit boundary (LIVE-9A) and reported in readiness.
        Single persisted authority — these are the real limits (not the dead Trading-Rules fields).
      </p>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        {field('Daily MTM Limit (₹)', dailyMtmLimit, setDailyMtmLimit, '7500')}
        {field('Daily Loss Limit (₹)', dailyLossLimit, setDailyLossLimit, '7500')}
        {field('Max Open Orders', maxOpenOrders, setMaxOpenOrders, '1')}
        {field('Max Lots Per Order', maxLotsPerOrder, setMaxLotsPerOrder, '1', '(safety ceiling — strategy lots are the execution source)')}
      </div>
      <div className="flex items-center gap-3 pt-2">
        <button
          type="button"
          onClick={save}
          className="bg-blue-600 hover:bg-blue-500 text-white px-4 py-2 rounded-md text-sm font-medium"
        >
          Save Risk Limits
        </button>
        {status && <span className="text-sm text-gray-400">{status}</span>}
      </div>
      <div className="text-xs text-gray-500 pt-1">
        Configured: <span className={meta.configured ? 'text-green-400' : 'text-yellow-400'}>{String(meta.configured)}</span>
        {'  ·  '}Enforced: <span className={meta.enforced ? 'text-green-400' : 'text-red-400'}>{String(meta.enforced)}</span>
      </div>
    </div>
  );
};

export default RiskLimitsSettings;
