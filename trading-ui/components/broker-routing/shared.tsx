'use client'

import React from 'react';

// Phase F decomposition — types, constants, and small shared render helpers
// used by BrokerRoutingSettings (parent) and its three extracted sections
// (Accounts / Routing / Readiness). Nothing here fetches or polls; it is a
// pure leaf module.

export type Broker = 'FYERS' | 'DHAN' | 'ZERODHA';
export type Mode = 'PAPER' | 'LIVE';
export type TokenStatus = 'UNKNOWN' | 'MISSING' | 'VALID' | 'EXPIRED' | 'INVALID';

// Lint-safe error message extraction (PR #2 review: no-explicit-any in catches)
export const errMsg = (e: unknown, fallback: string): string =>
  e instanceof Error && e.message ? e.message : fallback;

export interface Roles {
  marketData: boolean;
  historicalData: boolean;
  strategyExecution: boolean;
  qtpExecution: boolean;
  manualExecution: boolean;
}

export interface Account {
  id: string;
  broker: Broker;
  accountName: string;
  clientId: string;
  enabled: boolean;
  roles: Roles;
  tokenStatus: TokenStatus;
  lastValidatedAt: string | null;
  notes: string;
  apiKeyMasked: string | null;
  appIdMasked: string | null;
  hasApiSecret: boolean;
  maskedToken: string | null;
  tokenFile: string | null;
}

export interface Routing {
  marketDataProvider: Broker;
  historicalDataProvider: Broker;
  strategyExecutionBroker: Broker;
  qtpExecutionBroker: Broker;
  manualExecutionBroker: Broker;
  strategyExecutionMode: Mode;
  qtpExecutionMode: Mode;
  manualExecutionMode: Mode;
}

export const ROLE_LABELS: { key: keyof Roles; label: string }[] = [
  { key: 'marketData', label: 'Market Data' },
  { key: 'historicalData', label: 'Historical Data' },
  { key: 'strategyExecution', label: 'Strategy Exec (Zerodha only)' },
  { key: 'qtpExecution', label: 'QTP Exec' },
  { key: 'manualExecution', label: 'Manual Exec' },
];

export const DATA_BROKERS: Broker[] = ['FYERS', 'DHAN'];
export const QTP_MANUAL_BROKERS: Broker[] = ['FYERS', 'DHAN', 'ZERODHA'];
export const ALL_BROKERS: Broker[] = ['FYERS', 'DHAN', 'ZERODHA'];
export const LIVE_BLOCKED_MSG = 'LIVE execution adapter not implemented yet.';

// ── Readiness (BA-4, read-only) ────────────────────────────────────────────
export interface RoleReadiness {
  provider?: string;
  broker?: string;
  mode?: string;
  status: string;            // READY | PAPER_READY | BLOCKED | WARN | UNKNOWN | LIVE_BLOCKED
  reason?: string | null;
  tokenStatus?: string;
  accountId?: string | null;
  accountName?: string | null;
  enabled?: boolean;
  accountConfigured?: boolean;
  roleAssignmentValid?: boolean;
  hasApiKey?: boolean;
  hasApiSecret?: boolean;
  liveAllowed?: boolean;
  zerodhaProfile?: {
    profileValidated?: boolean;
    tokenStatus?: string;
    lastValidatedAt?: string | null;
    nfoAvailable?: boolean;
    productAvailable?: boolean;
    orderTypesAvailable?: boolean;
    capabilities?: Record<string, boolean>;
  };
}
export interface Readiness {
  roles: Record<string, RoleReadiness>;
  overallStatus: string;
  warnings: string[];
  liveBlockedReason?: string;
}

// ── Operator-controlled LIVE capability (LIVE-11B/11C) ─────────────────────
// Distinct from strategyExecutionMode (routing). This is the operator authorization
// switch only — it never disengages the kill switch, changes execution mode, logs
// into the broker, or places any order. GET/PUT /api/v1/live/capability.
export interface OperatorCapability {
  enabled?: boolean;
  enabledBy?: string | null;
  enabledAt?: string | null;
  disabledBy?: string | null;
  disabledAt?: string | null;
  reason?: string | null;
}

// Server arm state (LIVE-12, GET/PUT /api/v1/live/execution-arm). "This host is
// intentionally allowed to send real broker orders" — separate from Authorization.
export interface ExecutionArm {
  armed?: boolean;
  armedBy?: string | null;
  armedAt?: string | null;
  disarmedBy?: string | null;
  disarmedAt?: string | null;
  reason?: string | null;
}

export const fmtCapIso = (iso?: string | null): string => {
  if (!iso) return '—';
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
};

// Operator identity is NOT free-typed and NOT hardcoded. It is sourced from the backend
// (GET /api/v1/system/info → operatorIdentity, configured via app config/env). It is
// null when unconfigured — authorization is then blocked (fail-closed, no default).
export interface SystemInfo {
  operatorIdentity?: string | null;
  version?: string;
  gitCommit?: string | null;
  startedAt?: string | null;
  backendTime?: string | null;
}

// Read-only LIVE readiness verdict (GET /api/v1/live/readiness). Default NO-GO.
export interface LiveReadinessVerdict {
  liveReady?: boolean;
  killSwitchEngaged?: boolean;
  capabilityImplemented?: boolean;
  operatorCapabilityEnabled?: boolean;
  executionMode?: string;
  blockers?: string[];
  warnings?: string[];
  evidence?: Record<string, unknown>;
}

// One preparation step from GET /api/v1/live/execution-mode → preparation[]. Phase 2a
// moved the display of these from the dashboard ExecutionModePanel into the Broker
// Routing readiness gate (the single home for LIVE readiness detail). Data ownership is
// unchanged — StrategyProvider's useExecutionMode() poll supplies them; this is a type
// for the display-only move (no new fetch, no mutation).
export interface PrepStep {
  step: string;
  ok: boolean | null;
  recoverable: boolean;
  message: string;
}

// One readiness row: label + value chip + ok flag + remediation action (shown only when
// not ok). The OK/NOT-OK condition comes 100% from backend evidence; the remediation
// label is a fixed UI hint per condition (no readiness logic computed in the frontend).
export interface ReadinessRow {
  label: string;
  display: string;        // ✅ / ❌ / ON / OFF / ENABLED / DISABLED
  ok: boolean;
  remediation: string;    // what the operator should do when not ok
}

export const STATUS_STYLE: Record<string, { label: string; cls: string }> = {
  READY:       { label: 'READY',        cls: 'bg-green-900/40 text-green-300 border-green-700' },
  PAPER_READY: { label: 'PAPER READY',  cls: 'bg-blue-900/40 text-blue-300 border-blue-700' },
  WARN:        { label: 'WARN',         cls: 'bg-yellow-900/40 text-yellow-300 border-yellow-700' },
  BLOCKED:     { label: 'BLOCKED',      cls: 'bg-red-900/40 text-red-300 border-red-700' },
  LIVE_BLOCKED:{ label: 'LIVE BLOCKED', cls: 'bg-orange-900/40 text-orange-300 border-orange-700' },
  UNKNOWN:     { label: 'UNKNOWN',      cls: 'bg-gray-800 text-gray-400 border-gray-600' },
};

export const chipCls = 'inline-block text-xs px-2 py-0.5 rounded border';

// Deployment-checklist rows from backend evidence ONLY (no FE evaluation). Moved here
// in Phase 2b so BOTH the Broker Routing readiness gate and the dashboard PAPER→LIVE
// confirmation modal render the SAME 11 rows from one derivation — the operator sees an
// identical checklist wherever it appears. Each row's OK condition is backend truth
// (GET /api/v1/live/readiness → evidence); the remediation label is a fixed UI hint.
export function buildChecklist(liveRdy: LiveReadinessVerdict | null): ReadinessRow[] {
  const ev = (liveRdy?.evidence || {}) as Record<string, unknown>;
  const b = (k: string): boolean | null => {
    const v = ev[k];
    return v === true ? true : v === false ? false : null;
  };
  const yn = (v: boolean | null) => (v === true ? '✅ Ready' : '❌ Not Ready');
  const ksEngaged = liveRdy?.killSwitchEngaged === true;
  const techCap = liveRdy?.capabilityImplemented === true;
  const auth = liveRdy?.operatorCapabilityEnabled === true;
  return [
    { label: 'Operator Authorization', display: auth ? '✅ Ready' : '❌ Not Ready', ok: auth, remediation: 'Enable LIVE Authorization (Broker Routing)' },
    { label: 'Technical Capability', display: techCap ? '✅ Ready' : '❌ Not Ready', ok: techCap, remediation: 'Execution pipeline unavailable — check backend health/build' },
    { label: 'Server Armed', display: yn(b('executionArmed')), ok: b('executionArmed') === true, remediation: 'Arm this host for LIVE execution (Broker Routing)' },
    { label: 'Kill Switch', display: ksEngaged ? '❌ Not Ready' : '✅ Ready', ok: !ksEngaged, remediation: 'Disengage the Kill Switch' },
    { label: 'Broker Session', display: yn(b('brokerSessionReady')), ok: b('brokerSessionReady') === true, remediation: 'Validate Zerodha account (Broker Accounts → Validate)' },
    { label: 'Instrument Master', display: yn(b('instrumentMasterReady')), ok: b('instrumentMasterReady') === true, remediation: 'Refresh instruments master (instruments.csv)' },
    { label: 'Static IP', display: yn(b('staticIpv4Ok')), ok: b('staticIpv4Ok') === true, remediation: 'Whitelist the current egress IP with the broker' },
    { label: 'Risk Configuration', display: yn(b('riskLimitsConfigured')), ok: b('riskLimitsConfigured') === true, remediation: 'Configure Risk Limits (Risk settings)' },
    { label: 'Market Data', display: yn(b('marketDataFresh')), ok: b('marketDataFresh') === true, remediation: 'Start the engine / wait for fresh ticks' },
    { label: 'Day Open', display: yn(b('dayOpenOk')), ok: b('dayOpenOk') === true, remediation: 'Wait for 09:15 day-open capture' },
    { label: 'Reconciliation', display: yn(b('reconLoopHealthyOrOff')), ok: b('reconLoopHealthyOrOff') === true, remediation: 'Resolve in-flight/UNKNOWN live orders; recon loop must be healthy' },
  ];
}

export const ReadinessChips = ({ r, isExec }: { r?: RoleReadiness; isExec: boolean }) => {
  if (!r) return null;
  const st = STATUS_STYLE[r.status] || STATUS_STYLE.UNKNOWN;
  return (
    <div className="flex flex-wrap items-center gap-1.5 mt-1" title={r.reason || undefined}>
      <span className={`${chipCls} ${st.cls}`}>{st.label}</span>
      {isExec && <span className={`${chipCls} bg-orange-900/30 text-orange-300 border-orange-800`}>LIVE BLOCKED</span>}
      {isExec && r.accountConfigured === false && (
        <span className={`${chipCls} bg-yellow-900/30 text-yellow-300 border-yellow-800`}>ACCOUNT MISSING</span>
      )}
      {!isExec && r.tokenStatus && r.tokenStatus !== 'VALID' && (
        <span className={`${chipCls} bg-gray-800 text-gray-300 border-gray-600`}>TOKEN {r.tokenStatus}</span>
      )}
      {r.accountName && (
        <span className={`${chipCls} bg-gray-800 text-gray-400 border-gray-700`}>{r.accountName}</span>
      )}
      {r.reason && <span className="text-xs text-gray-500">· {r.reason}</span>}
    </div>
  );
};

export const emptyAccountForm = () => ({
  id: '' as string,
  broker: 'FYERS' as Broker,
  accountName: '',
  clientId: '',
  enabled: false,
  roles: {
    marketData: false,
    historicalData: false,
    strategyExecution: false,
    qtpExecution: false,
    manualExecution: false,
  } as Roles,
  tokenStatus: 'UNKNOWN' as TokenStatus,
  notes: '',
  apiKey: '',
  apiSecret: '',
});

export type AccountForm = ReturnType<typeof emptyAccountForm>;

export const tokenBadge = (s: TokenStatus) => {
  const map: Record<TokenStatus, string> = {
    VALID: 'text-green-400',
    UNKNOWN: 'text-gray-400',
    MISSING: 'text-yellow-400',
    EXPIRED: 'text-orange-400',
    INVALID: 'text-red-400',
  };
  return map[s] || 'text-gray-400';
};

export const selectCls =
  'w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500';
export const inputCls =
  'w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white placeholder-gray-400 focus:outline-none focus:border-blue-500';

// ── Mode toggle (LIVE permanently disabled) ───────────────────────────────
export const ModeToggle = ({ value }: { value: Mode }) => (
  <div>
    <div className="flex gap-2 p-1 bg-gray-800 rounded-lg w-fit">
      <span
        className={`px-4 py-1.5 text-sm font-medium rounded-md ${
          value === 'PAPER' ? 'bg-blue-600 text-white' : 'text-gray-400'
        }`}
      >
        📝 PAPER
      </span>
      <span
        className="px-4 py-1.5 text-sm font-medium rounded-md text-gray-600 cursor-not-allowed"
        title={LIVE_BLOCKED_MSG}
      >
        🔒 LIVE
      </span>
    </div>
    <p className="text-xs text-gray-500 mt-1">{LIVE_BLOCKED_MSG}</p>
  </div>
);
