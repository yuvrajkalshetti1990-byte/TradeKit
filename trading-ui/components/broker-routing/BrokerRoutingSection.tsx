'use client'

import React from 'react';
import {
  DATA_BROKERS, ModeToggle, QTP_MANUAL_BROKERS, ReadinessChips,
  selectCls, type Readiness, type Routing,
} from './shared';

/**
 * Phase F decomposition — the "Routing" responsibility (Data Providers + QTP
 * Execution + Manual Execution role/broker assignment). Pure presentational;
 * `routing` state, `saveRouting`, and the mount-scoped readiness poll all stay
 * owned by the parent BrokerRoutingSettings.
 *
 * Exported as TWO components (not one) so the parent can render them in their
 * original visual positions — the Strategy Execution / Readiness section sits
 * between Data Providers and QTP Execution in the existing layout, and this
 * decomposition does not reorder the page.
 */

export function DataProvidersSection({
  routing,
  readiness,
  onSetRoutingField,
}: {
  routing: Routing;
  readiness: Readiness | null;
  onSetRoutingField: (field: keyof Routing, value: string) => void;
}) {
  return (
    <section className="space-y-4">
      <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">1. Data Providers</h4>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div>
          <label className="block text-sm text-gray-400 mb-1">Market Data Provider</label>
          <select
            className={selectCls}
            value={routing.marketDataProvider}
            onChange={(e) => onSetRoutingField('marketDataProvider', e.target.value)}
          >
            {DATA_BROKERS.map((b) => (
              <option key={b} value={b}>{b}</option>
            ))}
          </select>
          <ReadinessChips r={readiness?.roles?.marketData} isExec={false} />
        </div>
        <div>
          <label className="block text-sm text-gray-400 mb-1">Historical Data Provider</label>
          <select
            className={selectCls}
            value={routing.historicalDataProvider}
            onChange={(e) => onSetRoutingField('historicalDataProvider', e.target.value)}
          >
            {DATA_BROKERS.map((b) => (
              <option key={b} value={b}>{b}</option>
            ))}
          </select>
          <ReadinessChips r={readiness?.roles?.historicalData} isExec={false} />
        </div>
      </div>
    </section>
  );
}

export function QtpManualExecutionSection({
  routing,
  readiness,
  savingRouting,
  routingMsg,
  onSetRoutingField,
  onSaveRouting,
}: {
  routing: Routing;
  readiness: Readiness | null;
  savingRouting: boolean;
  routingMsg: string | null;
  onSetRoutingField: (field: keyof Routing, value: string) => void;
  onSaveRouting: () => void;
}) {
  return (
    <>
      {/* ── QTP Execution ──────────────────────────────────────────── */}
      <section className="space-y-4">
        <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">3. QTP Execution</h4>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div>
            <label className="block text-sm text-gray-400 mb-1">Broker</label>
            <select
              className={selectCls}
              value={routing.qtpExecutionBroker}
              onChange={(e) => onSetRoutingField('qtpExecutionBroker', e.target.value)}
            >
              {QTP_MANUAL_BROKERS.map((b) => (
                <option key={b} value={b}>{b}</option>
              ))}
            </select>
          </div>
          <div>
            <label className="block text-sm text-gray-400 mb-1">Mode</label>
            <ModeToggle value={routing.qtpExecutionMode} />
          </div>
        </div>
        <ReadinessChips r={readiness?.roles?.qtpExecution} isExec={true} />
      </section>

      {/* ── Manual Execution ───────────────────────────────────────── */}
      <section className="space-y-4">
        <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">4. Manual Execution</h4>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div>
            <label className="block text-sm text-gray-400 mb-1">Broker</label>
            <select
              className={selectCls}
              value={routing.manualExecutionBroker}
              onChange={(e) => onSetRoutingField('manualExecutionBroker', e.target.value)}
            >
              {QTP_MANUAL_BROKERS.map((b) => (
                <option key={b} value={b}>{b}</option>
              ))}
            </select>
          </div>
          <div>
            <label className="block text-sm text-gray-400 mb-1">Mode</label>
            <ModeToggle value={routing.manualExecutionMode} />
          </div>
        </div>
        <ReadinessChips r={readiness?.roles?.manualExecution} isExec={true} />

        <div className="flex items-center gap-3">
          <button
            onClick={onSaveRouting}
            disabled={savingRouting}
            className="px-4 py-2 bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white rounded-md text-sm"
          >
            {savingRouting ? 'Saving…' : '💾 Save Routing'}
          </button>
          {routingMsg && <span className="text-sm text-gray-300">{routingMsg}</span>}
        </div>
      </section>
    </>
  );
}
