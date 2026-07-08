'use client'

import { usePolling } from '@/hooks/usePolling';
import React, { useCallback, useEffect, useState } from 'react';

// ── Types ────────────────────────────────────────────────────────────────
type Broker = 'FYERS' | 'DHAN' | 'ZERODHA';
type Mode = 'PAPER' | 'LIVE';
type TokenStatus = 'UNKNOWN' | 'MISSING' | 'VALID' | 'EXPIRED' | 'INVALID';

// Lint-safe error message extraction (PR #2 review: no-explicit-any in catches)
const errMsg = (e: unknown, fallback: string): string =>
  e instanceof Error && e.message ? e.message : fallback;

interface Roles {
  marketData: boolean;
  historicalData: boolean;
  strategyExecution: boolean;
  qtpExecution: boolean;
  manualExecution: boolean;
}

interface Account {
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

interface Routing {
  marketDataProvider: Broker;
  historicalDataProvider: Broker;
  strategyExecutionBroker: Broker;
  qtpExecutionBroker: Broker;
  manualExecutionBroker: Broker;
  strategyExecutionMode: Mode;
  qtpExecutionMode: Mode;
  manualExecutionMode: Mode;
}

const ROLE_LABELS: { key: keyof Roles; label: string }[] = [
  { key: 'marketData', label: 'Market Data' },
  { key: 'historicalData', label: 'Historical Data' },
  { key: 'strategyExecution', label: 'Strategy Exec (Zerodha only)' },
  { key: 'qtpExecution', label: 'QTP Exec' },
  { key: 'manualExecution', label: 'Manual Exec' },
];

const DATA_BROKERS: Broker[] = ['FYERS', 'DHAN'];
const QTP_MANUAL_BROKERS: Broker[] = ['FYERS', 'DHAN', 'ZERODHA'];
const ALL_BROKERS: Broker[] = ['FYERS', 'DHAN', 'ZERODHA'];
const LIVE_BLOCKED_MSG = 'LIVE execution adapter not implemented yet.';

// ── Readiness (BA-4, read-only) ────────────────────────────────────────────
interface RoleReadiness {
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
interface Readiness {
  roles: Record<string, RoleReadiness>;
  overallStatus: string;
  warnings: string[];
  liveBlockedReason?: string;
}

// ── Operator-controlled LIVE capability (LIVE-11B/11C) ─────────────────────
// Distinct from strategyExecutionMode (routing). This is the operator authorization
// switch only — it never disengages the kill switch, changes execution mode, logs
// into the broker, or places any order. GET/PUT /api/v1/live/capability.
interface OperatorCapability {
  enabled?: boolean;
  enabledBy?: string | null;
  enabledAt?: string | null;
  disabledBy?: string | null;
  disabledAt?: string | null;
  reason?: string | null;
}

// Server arm state (LIVE-12, GET/PUT /api/v1/live/execution-arm). "This host is
// intentionally allowed to send real broker orders" — separate from Authorization.
interface ExecutionArm {
  armed?: boolean;
  armedBy?: string | null;
  armedAt?: string | null;
  disarmedBy?: string | null;
  disarmedAt?: string | null;
  reason?: string | null;
}

const fmtCapIso = (iso?: string | null): string => {
  if (!iso) return '—';
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
};

// Operator identity is NOT free-typed and NOT hardcoded. It is sourced from the backend
// (GET /api/v1/system/info → operatorIdentity, configured via app config/env). It is
// null when unconfigured — authorization is then blocked (fail-closed, no default).
interface SystemInfo {
  operatorIdentity?: string | null;
  version?: string;
  gitCommit?: string | null;
  startedAt?: string | null;
  backendTime?: string | null;
}

// Read-only LIVE readiness verdict (GET /api/v1/live/readiness). Default NO-GO.
interface LiveReadinessVerdict {
  liveReady?: boolean;
  killSwitchEngaged?: boolean;
  capabilityImplemented?: boolean;
  operatorCapabilityEnabled?: boolean;
  executionMode?: string;
  blockers?: string[];
  warnings?: string[];
  evidence?: Record<string, unknown>;
}

// One readiness row: label + value chip + ok flag + remediation action (shown only when
// not ok). The OK/NOT-OK condition comes 100% from backend evidence; the remediation
// label is a fixed UI hint per condition (no readiness logic computed in the frontend).
interface ReadinessRow {
  label: string;
  display: string;        // ✅ / ❌ / ON / OFF / ENABLED / DISABLED
  ok: boolean;
  remediation: string;    // what the operator should do when not ok
}

const STATUS_STYLE: Record<string, { label: string; cls: string }> = {
  READY:       { label: 'READY',        cls: 'bg-green-900/40 text-green-300 border-green-700' },
  PAPER_READY: { label: 'PAPER READY',  cls: 'bg-blue-900/40 text-blue-300 border-blue-700' },
  WARN:        { label: 'WARN',         cls: 'bg-yellow-900/40 text-yellow-300 border-yellow-700' },
  BLOCKED:     { label: 'BLOCKED',      cls: 'bg-red-900/40 text-red-300 border-red-700' },
  LIVE_BLOCKED:{ label: 'LIVE BLOCKED', cls: 'bg-orange-900/40 text-orange-300 border-orange-700' },
  UNKNOWN:     { label: 'UNKNOWN',      cls: 'bg-gray-800 text-gray-400 border-gray-600' },
};

const chipCls = 'inline-block text-xs px-2 py-0.5 rounded border';

const ReadinessChips = ({ r, isExec }: { r?: RoleReadiness; isExec: boolean }) => {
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

const emptyAccountForm = () => ({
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

type AccountForm = ReturnType<typeof emptyAccountForm>;

const tokenBadge = (s: TokenStatus) => {
  const map: Record<TokenStatus, string> = {
    VALID: 'text-green-400',
    UNKNOWN: 'text-gray-400',
    MISSING: 'text-yellow-400',
    EXPIRED: 'text-orange-400',
    INVALID: 'text-red-400',
  };
  return map[s] || 'text-gray-400';
};

const selectCls =
  'w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500';
const inputCls =
  'w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white placeholder-gray-400 focus:outline-none focus:border-blue-500';

// ── Mode toggle (LIVE permanently disabled) ───────────────────────────────
const ModeToggle = ({ value }: { value: Mode }) => (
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

const BrokerRoutingSettings = () => {
  const [routing, setRouting] = useState<Routing | null>(null);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [savingRouting, setSavingRouting] = useState(false);
  const [routingMsg, setRoutingMsg] = useState<string | null>(null);
  const [form, setForm] = useState<AccountForm | null>(null);
  const [accountMsg, setAccountMsg] = useState<string | null>(null);
  const [readiness, setReadiness] = useState<Readiness | null>(null);
  const [validatingId, setValidatingId] = useState<string | null>(null);
  const [loginLoadingId, setLoginLoadingId] = useState<string | null>(null);
  const [exchangingId, setExchangingId] = useState<string | null>(null);
  // Operator LIVE authorization (status only — orchestrated by Execution Mode).
  const [capability, setCapability] = useState<OperatorCapability | null>(null);
  // LIVE readiness verdict (read-only; the single source for the readiness summary).
  const [liveRdy, setLiveRdy] = useState<LiveReadinessVerdict | null>(null);
  const [sysInfo, setSysInfo] = useState<SystemInfo | null>(null);
  const [arm, setArm] = useState<ExecutionArm | null>(null);
  const [lastChecked, setLastChecked] = useState<Date | null>(null);
  const [showLiveConfirm, setShowLiveConfirm] = useState(false);   // PAPER→LIVE checkpoint
  const [liveSwitchBusy, setLiveSwitchBusy] = useState(false);
  const [syncSteps, setSyncSteps] = useState<{ step: string; ok: boolean; error?: string }[] | null>(null);
  const REFRESH_MS = 5000;

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [rRes, aRes, rdRes, capRes, liveRes, sysRes, armRes] = await Promise.all([
        fetch('/api/v1/broker/routing'),
        fetch('/api/v1/broker/accounts'),
        fetch('/api/v1/broker/routing/readiness'),
        fetch('/api/v1/live/capability'),
        fetch('/api/v1/live/readiness'),
        fetch('/api/v1/system/info'),
        fetch('/api/v1/live/execution-arm'),
      ]);
      const rJson = await rRes.json();
      const aJson = await aRes.json();
      if (!rRes.ok) throw new Error(rJson.detail || 'Failed to load routing');
      if (!aRes.ok) throw new Error(aJson.detail || 'Failed to load accounts');
      setRouting(rJson.data);
      setAccounts(aJson.data || []);
      // Readiness is best-effort/read-only — never block the panel if it fails.
      if (rdRes.ok) {
        const rdJson = await rdRes.json();
        setReadiness(rdJson.data || null);
      }
      // Operator authorization — best-effort; default OFF view if it fails.
      if (capRes.ok) {
        const capJson = await capRes.json();
        setCapability(capJson.data || null);
      }
      // LIVE readiness — best-effort, read-only; single source for the summary.
      if (liveRes.ok) {
        const liveJson = await liveRes.json();
        setLiveRdy(liveJson.data || null);
      }
      // System/build info + configured operator identity (read-only).
      if (sysRes.ok) {
        const sysJson = await sysRes.json();
        setSysInfo(sysJson.data || null);
      }
      // Server arm state (default disarmed).
      if (armRes.ok) {
        const armJson = await armRes.json();
        setArm(armJson.data || null);
      }
      setLastChecked(new Date());
    } catch (e) {
      setError(errMsg(e, 'Failed to load broker settings'));
    } finally {
      setLoading(false);
    }
  }, []);

  // Refresh readiness after a routing/account change without a full reload.
  const refreshReadiness = useCallback(async () => {
    try {
      const res = await fetch('/api/v1/broker/routing/readiness');
      if (res.ok) setReadiness((await res.json()).data || null);
    } catch { /* read-only; ignore */ }
  }, []);

  // Refresh ONLY the LIVE readiness verdict + authorization record (read-only).
  const refreshLive = useCallback(async () => {
    try {
      const [liveRes, capRes, sysRes, armRes] = await Promise.all([
        fetch('/api/v1/live/readiness'),
        fetch('/api/v1/live/capability'),
        fetch('/api/v1/system/info'),
        fetch('/api/v1/live/execution-arm'),
      ]);
      if (liveRes.ok) setLiveRdy((await liveRes.json()).data || null);
      if (capRes.ok) setCapability((await capRes.json()).data || null);
      if (sysRes.ok) setSysInfo((await sysRes.json()).data || null);
      if (armRes.ok) setArm((await armRes.json()).data || null);
      setLastChecked(new Date());
    } catch { /* read-only; ignore */ }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  // Keep the readiness summary live so Overall always matches backend (5s poll).
  // Phase 10: shared hook; immediate:false — loadAll() above owns the initial load.
  usePolling(refreshLive, REFRESH_MS, { immediate: false, deps: [refreshLive] });

  // Detect zerodha_callback from Kite OAuth callback redirect.
  // Backend stores the raw request_token and forwards only an opaque callback_id here.
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const params = new URLSearchParams(window.location.search);
    const callbackId = params.get('zerodha_callback');
    if (!callbackId) return;
    // Remove the param from the URL immediately (one-time use).
    params.delete('zerodha_callback');
    const newSearch = params.toString();
    window.history.replaceState({}, '', newSearch ? `?${newSearch}` : window.location.pathname);
    // Wait for accounts to load, then find the first enabled Zerodha account.
    const doExchange = async () => {
      let accts = accounts;
      if (accts.length === 0) {
        try {
          const res = await fetch('/api/v1/broker/accounts');
          const json = await res.json();
          accts = json.data || [];
        } catch { return; }
      }
      const zerodhaAcct = accts.find((a) => a.broker === 'ZERODHA');
      if (!zerodhaAcct) {
        setAccountMsg('⚠️ Zerodha login completed but no Zerodha account found — add a Zerodha account first.');
        return;
      }
      await exchangeZerodhaToken(zerodhaAcct.id, callbackId);
    };
    doExchange();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);  // run once on mount only — accounts may not be loaded yet, handled inside

  const loginZerodha = async (accountId: string) => {
    setLoginLoadingId(accountId);
    setAccountMsg(null);
    try {
      const res = await fetch(`/api/v1/broker/accounts/${accountId}/zerodha/login-url`);
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Failed to get login URL');
      const loginUrl: string = json.data?.loginUrl;
      if (!loginUrl) throw new Error('Backend returned no loginUrl');
      window.open(loginUrl, '_blank', 'noopener,noreferrer');
      setAccountMsg('Zerodha login opened in a new tab. Complete login and return here — the token will be auto-linked.');
    } catch (e) {
      setAccountMsg(`❌ ${errMsg(e, 'Failed to get Zerodha login URL')}`);
    } finally {
      setLoginLoadingId(null);
    }
  };

  const exchangeZerodhaToken = async (accountId: string, callbackId: string) => {
    setExchangingId(accountId);
    setAccountMsg('Exchanging Zerodha token…');
    try {
      const res = await fetch(`/api/v1/broker/accounts/${accountId}/zerodha/exchange-token`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ callback_id: callbackId }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Token exchange failed');
      const d = json.data;
      setAccountMsg(
        d?.tokenStatus === 'VALID'
          ? `✅ Zerodha token VALID — profile linked`
          : `⚠️ Token exchanged but status: ${d?.tokenStatus || 'UNKNOWN'}`
      );
      await loadAll();
    } catch (e) {
      setAccountMsg(`❌ Token exchange failed: ${errMsg(e, 'Unknown error')}`);
    } finally {
      setExchangingId(null);
    }
  };

  const setRoutingField = (field: keyof Routing, value: string) =>
    setRouting((prev) => (prev ? { ...prev, [field]: value } : prev));

  const saveRouting = async () => {
    if (!routing) return;
    setSavingRouting(true);
    setRoutingMsg(null);
    try {
      const res = await fetch('/api/v1/broker/routing', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(routing),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Save failed');
      setRouting(json.data);
      setRoutingMsg('✅ Routing saved');
      refreshReadiness();
    } catch (e) {
      setRoutingMsg(`❌ ${errMsg(e, 'Save failed')}`);
    } finally {
      setSavingRouting(false);
    }
  };

  // ── Operator LIVE authorization (LIVE-11C/11D) ──────────────────────────
  // Deployment checklist rows from backend evidence ONLY (no FE evaluation). Order
  // matches the deployment-checklist spec; each row's OK condition is backend truth,
  // the remediation label is a fixed UI hint.
  const buildChecklist = (): ReadinessRow[] => {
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
      { label: 'Operator Authorization', display: auth ? '✅ Ready' : '❌ Not Ready', ok: auth, remediation: 'Enable LIVE Authorization above' },
      { label: 'Technical Capability', display: techCap ? '✅ Ready' : '❌ Not Ready', ok: techCap, remediation: 'Execution pipeline unavailable — check backend health/build' },
      { label: 'Server Armed', display: yn(b('executionArmed')), ok: b('executionArmed') === true, remediation: 'Arm this host for LIVE execution (control below)' },
      { label: 'Kill Switch', display: ksEngaged ? '❌ Not Ready' : '✅ Ready', ok: !ksEngaged, remediation: 'Disengage the Kill Switch' },
      { label: 'Broker Session', display: yn(b('brokerSessionReady')), ok: b('brokerSessionReady') === true, remediation: 'Validate Zerodha account (Broker Accounts → Validate)' },
      { label: 'Instrument Master', display: yn(b('instrumentMasterReady')), ok: b('instrumentMasterReady') === true, remediation: 'Refresh instruments master (instruments.csv)' },
      { label: 'Static IP', display: yn(b('staticIpv4Ok')), ok: b('staticIpv4Ok') === true, remediation: 'Whitelist the current egress IP with the broker' },
      { label: 'Risk Configuration', display: yn(b('riskLimitsConfigured')), ok: b('riskLimitsConfigured') === true, remediation: 'Configure Risk Limits (Risk settings)' },
      { label: 'Market Data', display: yn(b('marketDataFresh')), ok: b('marketDataFresh') === true, remediation: 'Start the engine / wait for fresh ticks' },
      { label: 'Day Open', display: yn(b('dayOpenOk')), ok: b('dayOpenOk') === true, remediation: 'Wait for 09:15 day-open capture' },
      { label: 'Reconciliation', display: yn(b('reconLoopHealthyOrOff')), ok: b('reconLoopHealthyOrOff') === true, remediation: 'Resolve in-flight/UNKNOWN live orders; recon loop must be healthy' },
    ];
  };

  // Execution Mode orchestrator (LIVE-12 revision) — the SINGLE operator control.
  // The backend auto-synchronizes every software-controlled gate (authorization, arm,
  // persist) then runs readiness. Mode is NEVER silently reverted; blockers are shown.
  // Switching to LIVE is allowed even when not ready (operator then fixes blockers).
  const orchestrateMode = async (mode: Mode) => {
    const operator = sysInfo?.operatorIdentity;
    if (!operator) { setRoutingMsg('❌ No operator identity configured. Mode change blocked.'); return; }
    setLiveSwitchBusy(true);
    setRoutingMsg(null);
    try {
      const res = await fetch('/api/v1/live/execution-mode', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode, reason: `Operator set execution mode ${mode}`, updatedBy: operator }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Mode change failed');
      const d = json.data;
      // Orchestrator returns its state (selectedMode/effectiveMode/...). Tolerate the
      // older {mode,readiness,syncSteps} shape too.
      const sel: Mode = (d.selectedMode || d.mode || mode) as Mode;
      setRouting((prev) => (prev ? { ...prev, strategyExecutionMode: sel } : prev));
      if (d.readiness) setLiveRdy(d.readiness);
      if (d.syncSteps) setSyncSteps(d.syncSteps);
      setRoutingMsg(
        sel === 'LIVE' ? '⚠️ LIVE — mode stays LIVE; resolve any blockers below'
        : '✅ Switched to PAPER');
      setShowLiveConfirm(false);
      refreshLive();
    } catch (e) {
      setRoutingMsg(`❌ ${errMsg(e, 'Mode change failed')}`);
    } finally {
      setLiveSwitchBusy(false);
    }
  };

  // ── Account form helpers ────────────────────────────────────────────────
  const startNew = () => {
    setAccountMsg(null);
    setForm(emptyAccountForm());
  };

  const startEdit = (a: Account) => {
    setAccountMsg(null);
    setForm({
      id: a.id,
      broker: a.broker,
      accountName: a.accountName,
      clientId: a.clientId,
      enabled: a.enabled,
      roles: { ...a.roles },
      tokenStatus: a.tokenStatus,
      notes: a.notes,
      apiKey: '', // never prefilled — leave blank to keep stored secret
      apiSecret: '',
    });
  };

  const setFormRole = (key: keyof Roles, val: boolean) =>
    setForm((prev) => (prev ? { ...prev, roles: { ...prev.roles, [key]: val } } : prev));

  const saveAccount = async () => {
    if (!form) return;
    setAccountMsg(null);
    const payload: Partial<Account> & { apiKey?: string; apiSecret?: string } = {
      broker: form.broker,
      accountName: form.accountName,
      clientId: form.clientId,
      enabled: form.enabled,
      roles: form.roles,
      tokenStatus: form.tokenStatus,
      notes: form.notes,
    };
    // Only send credentials if user typed something (blank keeps stored value).
    if (form.apiKey) payload.apiKey = form.apiKey;
    if (form.apiSecret) payload.apiSecret = form.apiSecret;

    try {
      const url = form.id
        ? `/api/v1/broker/accounts/${form.id}`
        : '/api/v1/broker/accounts';
      const res = await fetch(url, {
        method: form.id ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Save failed');
      setForm(null);
      await loadAll();
    } catch (e) {
      setAccountMsg(`❌ ${errMsg(e, 'Save failed')}`);
    }
  };

  const validateAccount = async (id: string) => {
    setAccountMsg(null);
    setValidatingId(id);
    try {
      const res = await fetch(`/api/v1/broker/accounts/${id}/validate`, { method: 'POST' });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Validation failed');
      const v = json.data?.validation;
      setAccountMsg(
        v?.status === 'VALID'
          ? `✅ Zerodha profile VALID (user ${v.user_id || '—'})`
          : `⚠️ Zerodha token ${v?.status || 'UNKNOWN'}${v?.reason ? ` — ${v.reason}` : ''}`
      );
      await loadAll();          // refresh account list + readiness
    } catch (e) {
      setAccountMsg(`❌ ${errMsg(e, 'Validation failed')}`);
    } finally {
      setValidatingId(null);
    }
  };

  const deleteAccount = async (id: string) => {
    if (!confirm('Delete this broker account?')) return;
    try {
      const res = await fetch(`/api/v1/broker/accounts/${id}`, { method: 'DELETE' });
      if (!res.ok) {
        const json = await res.json();
        throw new Error(json.detail || 'Delete failed');
      }
      await loadAll();
    } catch (e) {
      setAccountMsg(`❌ ${errMsg(e, 'Delete failed')}`);
    }
  };

  // Allowed brokers for the form's role selection depend on which roles are on.
  const formBrokerOptions = (): Broker[] => {
    if (!form) return ALL_BROKERS;
    if (form.roles.strategyExecution) return ['ZERODHA'];
    if (form.roles.marketData || form.roles.historicalData) return DATA_BROKERS;
    return ALL_BROKERS;
  };

  if (loading) {
    return <div className="text-gray-400 text-sm">Loading broker settings…</div>;
  }
  if (error) {
    return (
      <div className="space-y-3">
        <div className="text-red-400 text-sm">❌ {error}</div>
        <button onClick={loadAll} className="px-3 py-1.5 bg-gray-700 hover:bg-gray-600 text-white rounded-md text-sm">
          Retry
        </button>
      </div>
    );
  }

  return (
    <div className="space-y-8">
      <div>
        <h3 className="text-lg font-semibold text-white mb-1">🏦 Broker Accounts &amp; Routing</h3>
        <p className="text-gray-400 text-sm">
          Configure which broker owns each role. LIVE execution is disabled until adapters are implemented —
          all trading remains PAPER.
        </p>
        {readiness && (
          <div className="mt-2 flex items-center gap-2">
            <span className="text-xs text-gray-400">Overall readiness:</span>
            <span
              className={`${chipCls} ${
                readiness.overallStatus === 'OK'
                  ? STATUS_STYLE.READY.cls
                  : readiness.overallStatus === 'WARN'
                  ? STATUS_STYLE.WARN.cls
                  : STATUS_STYLE.BLOCKED.cls
              }`}
            >
              {readiness.overallStatus}
            </span>
            <span className="text-xs text-gray-500">(read-only · PAPER · LIVE blocked)</span>
          </div>
        )}
      </div>

      {/* ── Data Providers ─────────────────────────────────────────── */}
      {routing && (
        <section className="space-y-4">
          <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">1. Data Providers</h4>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-gray-400 mb-1">Market Data Provider</label>
              <select
                className={selectCls}
                value={routing.marketDataProvider}
                onChange={(e) => setRoutingField('marketDataProvider', e.target.value)}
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
                onChange={(e) => setRoutingField('historicalDataProvider', e.target.value)}
              >
                {DATA_BROKERS.map((b) => (
                  <option key={b} value={b}>{b}</option>
                ))}
              </select>
              <ReadinessChips r={readiness?.roles?.historicalData} isExec={false} />
            </div>
          </div>
        </section>
      )}

      {/* ── Strategy Execution ─────────────────────────────────────── */}
      {routing && (
        <section className="space-y-4">
          <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">2. Strategy Execution</h4>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-gray-400 mb-1">Broker</label>
              <select className={`${selectCls} opacity-70 cursor-not-allowed`} value="ZERODHA" disabled>
                <option value="ZERODHA">ZERODHA</option>
              </select>
              <p className="text-xs text-gray-500 mt-1">Strategy execution is fixed to Zerodha.</p>
            </div>
            <div>
              <label className="block text-sm text-gray-400 mb-1">Execution Mode</label>
              {/* The SINGLE operator control (LIVE-12 revision). Selecting a mode
                  orchestrates every software-controlled gate on the backend. */}
              <div className="flex gap-2 p-1 bg-gray-800 rounded-lg w-fit">
                <button
                  type="button"
                  onClick={() => routing.strategyExecutionMode !== 'PAPER' && !liveSwitchBusy && orchestrateMode('PAPER')}
                  disabled={liveSwitchBusy}
                  className={`px-4 py-1.5 text-sm font-medium rounded-md ${
                    routing.strategyExecutionMode === 'PAPER' ? 'bg-blue-600 text-white' : 'text-gray-400 hover:text-white'
                  }`}
                >
                  📝 PAPER
                </button>
                <button
                  type="button"
                  onClick={() => { if (routing.strategyExecutionMode !== 'LIVE' && !liveSwitchBusy) { setSyncSteps(null); setShowLiveConfirm(true); } }}
                  disabled={liveSwitchBusy || !sysInfo?.operatorIdentity}
                  title={!sysInfo?.operatorIdentity ? 'No operator identity configured' : 'Switch to LIVE (auto-synchronizes all gates)'}
                  className={`px-4 py-1.5 text-sm font-medium rounded-md ${
                    routing.strategyExecutionMode === 'LIVE' ? 'bg-red-600 text-white' : 'text-gray-400 hover:text-white'
                  } disabled:opacity-40 disabled:cursor-not-allowed`}
                >
                  {liveSwitchBusy ? '⏳ Syncing…' : '🔴 LIVE'}
                </button>
              </div>
              {syncSteps && (
                <div className="mt-2 text-[11px] space-y-0.5">
                  <div className="text-gray-400">Automatic synchronization:</div>
                  {syncSteps.map((s) => (
                    <div key={s.step} className={s.ok ? 'text-green-300' : 'text-red-300'}>
                      {s.ok ? '✓' : '✗'} {s.step}{s.error ? ` — ${s.error}` : ''}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
          <ReadinessChips r={readiness?.roles?.strategyExecution} isExec={true} />
          {(() => {
            const zp = readiness?.roles?.strategyExecution?.zerodhaProfile;
            if (!zp) return null;
            const cap = (ok: boolean | undefined, label: string) => (
              <span
                className={`${chipCls} ${ok ? 'bg-green-900/30 text-green-300 border-green-800' : 'bg-gray-800 text-gray-500 border-gray-700'}`}
              >
                {ok ? '✓' : '✗'} {label}
              </span>
            );
            return (
              <div className="flex flex-wrap items-center gap-1.5 mt-1">
                <span className="text-xs text-gray-400">Zerodha profile:</span>
                <span className={`${chipCls} bg-gray-800 text-gray-300 border-gray-600`}>
                  token {zp.tokenStatus || 'UNKNOWN'}
                </span>
                {zp.profileValidated && cap(zp.nfoAvailable, 'NFO')}
                {zp.profileValidated && cap(zp.capabilities?.mis || zp.capabilities?.nrml, 'MIS/NRML')}
                {zp.profileValidated && cap(zp.orderTypesAvailable, 'MARKET/LIMIT')}
                {!zp.profileValidated && (
                  <span className="text-xs text-gray-500">not validated — click Validate on the Zerodha account</span>
                )}
              </div>
            );
          })()}

          {/* ── LIVE Authorization (status indicator) — auto-synced by Execution Mode.
              No manual control: the Execution Mode selector orchestrates this. */}
          <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md space-y-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-medium text-white">LIVE Authorization</span>
              {capability?.enabled ? (
                <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>● ENABLED</span>
              ) : (
                <span className={`${chipCls} bg-green-900/40 text-green-300 border-green-700`}>○ DISABLED</span>
              )}
            </div>
            <p className="text-[11px] text-gray-500">
              Auto-synchronized when Execution Mode changes — shown for diagnostics only.
            </p>
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs">
              <div><span className="text-gray-500">Authorized By: </span><span className="text-gray-300">{capability?.enabledBy || '—'}</span></div>
              <div><span className="text-gray-500">Authorized At: </span><span className="text-gray-300">{fmtCapIso(capability?.enabledAt)}</span></div>
              <div><span className="text-gray-500">Disabled By: </span><span className="text-gray-300">{capability?.disabledBy || '—'}</span></div>
              <div><span className="text-gray-500">Disabled At: </span><span className="text-gray-300">{fmtCapIso(capability?.disabledAt)}</span></div>
              <div className="col-span-2 sm:col-span-3"><span className="text-gray-500">Reason: </span><span className="text-gray-300">{capability?.reason || '—'}</span></div>
            </div>
          </div>

          {/* ── Server Arm (status indicator) — auto-synced by Execution Mode. */}
          <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md space-y-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-medium text-white">Server Arm (this host)</span>
              {arm?.armed ? (
                <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>● ARMED</span>
              ) : (
                <span className={`${chipCls} bg-green-900/40 text-green-300 border-green-700`}>○ DISARMED</span>
              )}
            </div>
            <p className="text-[11px] text-gray-500">
              Auto-synchronized when Execution Mode changes — shown for diagnostics only.
            </p>
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs">
              <div><span className="text-gray-500">Armed By: </span><span className="text-gray-300">{arm?.armedBy || '—'}</span></div>
              <div><span className="text-gray-500">Armed At: </span><span className="text-gray-300">{fmtCapIso(arm?.armedAt)}</span></div>
              <div><span className="text-gray-500">Disarmed By: </span><span className="text-gray-300">{arm?.disarmedBy || '—'}</span></div>
              <div><span className="text-gray-500">Disarmed At: </span><span className="text-gray-300">{fmtCapIso(arm?.disarmedAt)}</span></div>
              <div className="col-span-2 sm:col-span-3"><span className="text-gray-500">Reason: </span><span className="text-gray-300">{arm?.reason || '—'}</span></div>
            </div>
          </div>

          {/* ── Deployment Checklist + Overall LIVE Status — LIVE-11E ───────
              Every value is sourced from GET /api/v1/live/readiness. No frontend
              readiness logic; the remediation hint per row is a fixed label. */}
          {(() => {
            const rows = buildChecklist();
            const liveReady = liveRdy?.liveReady === true;
            const blocked = rows.filter((r) => !r.ok);
            return (
              <>
                <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md">
                  <div className="text-sm font-medium text-white mb-2">Deployment Checklist</div>
                  {liveRdy === null ? (
                    <div className="text-xs text-gray-500">No readiness data.</div>
                  ) : (
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-1">
                      {rows.map((r) => (
                        <div key={r.label} className="flex items-center justify-between text-xs py-0.5">
                          <span className="text-gray-400">{r.label}</span>
                          <span className={r.ok ? 'text-green-300' : 'text-red-300'}>{r.display}</span>
                        </div>
                      ))}
                    </div>
                  )}
                  {/* Last refresh / interval / backend time */}
                  <div className="mt-3 pt-2 border-t border-gray-700/60 grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-[11px] text-gray-500">
                    <div>Last Checked: <span className="text-gray-300">{lastChecked ? lastChecked.toLocaleString() : '—'}</span></div>
                    <div>Auto Refresh: <span className="text-gray-300">Every {Math.round(REFRESH_MS / 1000)} seconds</span></div>
                    <div>Backend Time: <span className="text-gray-300">{fmtCapIso(sysInfo?.backendTime)}</span></div>
                  </div>
                </div>

                {/* Backend build information */}
                <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs">
                  <div className="col-span-2 sm:col-span-3 text-sm font-medium text-white mb-1">Backend Build</div>
                  <div><span className="text-gray-500">Version: </span><span className="text-gray-300">{sysInfo?.version || '—'}</span></div>
                  <div><span className="text-gray-500">Git Commit: </span><span className="text-gray-300 font-mono">{sysInfo?.gitCommit || '—'}</span></div>
                  <div><span className="text-gray-500">Started At: </span><span className="text-gray-300">{fmtCapIso(sysInfo?.startedAt)}</span></div>
                </div>

                {/* Blocking reason + remediation (only when not READY) */}
                {liveRdy !== null && !liveReady && blocked.length > 0 && (
                  <div className="mt-2 p-3 bg-red-950/20 border border-red-800/60 rounded-md">
                    <div className="text-sm font-medium text-red-200 mb-2">LIVE cannot start because</div>
                    <ul className="space-y-1.5">
                      {blocked.map((r) => (
                        <li key={r.label} className="text-xs">
                          <span className="text-red-300">• {r.label}</span>
                          <span className="text-gray-400"> — {r.remediation}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {/* Overall LIVE status + final PAPER→LIVE switch trigger */}
                <div className="mt-2 flex items-center justify-between gap-2 p-3 bg-[#111827] border border-gray-700 rounded-md">
                  <span className="text-sm font-medium text-white">Overall</span>
                  {liveRdy === null ? (
                    <span className={`${chipCls} bg-gray-800 text-gray-400 border-gray-600`}>UNKNOWN</span>
                  ) : liveReady ? (
                    <span className={`${chipCls} bg-green-900/40 text-green-300 border-green-700`}>🟢 LIVE READY</span>
                  ) : (
                    <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>🔴 LIVE BLOCKED</span>
                  )}
                </div>

                {/* Final LIVE confirmation (triggered by the Execution Mode selector).
                    Switching to LIVE auto-synchronizes capability + arm, then evaluates
                    readiness. Mode stays LIVE even if not ready — blockers are shown, never
                    silently reverted. Backend runtime gates are never bypassed. */}
                {showLiveConfirm && (
                  <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
                    <div className="bg-gray-900 border border-red-700/50 rounded-lg p-5 max-w-lg w-full max-h-[90vh] overflow-y-auto">
                      <h3 className="text-base font-bold text-red-300 mb-1">⚠ Enable LIVE Strategy Execution</h3>
                      <p className="text-xs text-gray-400 mb-3">You are about to enable LIVE Strategy Execution. The backend will automatically enable authorization + arm this host, then evaluate readiness. The mode stays LIVE even if a prerequisite is not yet satisfied — you then resolve the blocker. No order is placed by this action.</p>
                      <div className="grid grid-cols-1 gap-y-1 mb-3">
                        {rows.map((r) => (
                          <div key={r.label} className="flex items-center justify-between text-xs">
                            <span className="text-gray-400">{r.label}</span>
                            <span className={r.ok ? 'text-green-300' : 'text-red-300'}>{r.display}</span>
                          </div>
                        ))}
                      </div>
                      <div className="flex justify-end gap-2">
                        <button onClick={() => setShowLiveConfirm(false)}
                          className="px-3 py-1.5 text-xs rounded border border-gray-600 text-gray-300 hover:bg-gray-800">
                          Cancel
                        </button>
                        <button
                          onClick={() => orchestrateMode('LIVE')}
                          disabled={liveSwitchBusy}
                          className="px-3 py-1.5 text-xs font-bold rounded border bg-red-600/30 text-red-200 border-red-600/50 hover:bg-red-600/40 disabled:opacity-40 disabled:cursor-not-allowed"
                        >
                          {liveSwitchBusy ? 'Synchronizing…' : 'Confirm — Switch to LIVE'}
                        </button>
                      </div>
                    </div>
                  </div>
                )}
              </>
            );
          })()}
        </section>
      )}

      {/* ── QTP Execution ──────────────────────────────────────────── */}
      {routing && (
        <section className="space-y-4">
          <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">3. QTP Execution</h4>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-gray-400 mb-1">Broker</label>
              <select
                className={selectCls}
                value={routing.qtpExecutionBroker}
                onChange={(e) => setRoutingField('qtpExecutionBroker', e.target.value)}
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
      )}

      {/* ── Manual Execution ───────────────────────────────────────── */}
      {routing && (
        <section className="space-y-4">
          <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">4. Manual Execution</h4>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-gray-400 mb-1">Broker</label>
              <select
                className={selectCls}
                value={routing.manualExecutionBroker}
                onChange={(e) => setRoutingField('manualExecutionBroker', e.target.value)}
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
              onClick={saveRouting}
              disabled={savingRouting}
              className="px-4 py-2 bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white rounded-md text-sm"
            >
              {savingRouting ? 'Saving…' : '💾 Save Routing'}
            </button>
            {routingMsg && <span className="text-sm text-gray-300">{routingMsg}</span>}
          </div>
        </section>
      )}

      {/* ── Broker Accounts ────────────────────────────────────────── */}
      <section className="space-y-4">
        <div className="flex items-center justify-between">
          <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">5. Broker Accounts</h4>
          <button
            onClick={startNew}
            className="px-3 py-1.5 bg-green-600 hover:bg-green-700 text-white rounded-md text-sm"
          >
            ＋ Add Account
          </button>
        </div>

        {accountMsg && <div className="text-sm text-red-400">{accountMsg}</div>}

        {accounts.length === 0 && !form && (
          <p className="text-gray-500 text-sm">No broker accounts configured.</p>
        )}

        {/* Account list */}
        <div className="space-y-2">
          {accounts.map((a) => (
            <div
              key={a.id}
              className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 p-3 bg-gray-800 border border-gray-700 rounded-md"
            >
              <div className="min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-white font-medium">{a.accountName}</span>
                  <span className="text-xs px-2 py-0.5 bg-gray-700 rounded text-gray-300">{a.broker}</span>
                  {a.enabled ? (
                    <span className="text-xs text-green-400">● enabled</span>
                  ) : (
                    <span className="text-xs text-gray-500">○ disabled</span>
                  )}
                  <span className={`text-xs ${tokenBadge(a.tokenStatus)}`}>token: {a.tokenStatus}</span>
                </div>
                <div className="text-xs text-gray-400 mt-1">
                  {a.clientId && <span>client: {a.clientId} · </span>}
                  {a.apiKeyMasked && <span>key: {a.apiKeyMasked} · </span>}
                  <span>secret: {a.hasApiSecret ? 'set' : '—'} · </span>
                  <span>
                    roles:{' '}
                    {ROLE_LABELS.filter((r) => a.roles[r.key]).map((r) => r.key).join(', ') || 'none'}
                  </span>
                </div>
              </div>
              <div className="flex gap-2 flex-shrink-0">
                {a.broker === 'ZERODHA' && (
                  <>
                    <button
                      onClick={() => loginZerodha(a.id)}
                      disabled={loginLoadingId === a.id || exchangingId === a.id}
                      className="px-3 py-1 bg-green-700 hover:bg-green-600 disabled:opacity-50 text-white rounded text-xs"
                      title="Open Zerodha Kite login. After login, the token is auto-linked to this account."
                    >
                      {loginLoadingId === a.id ? 'Opening…' : exchangingId === a.id ? 'Linking…' : 'Login / Token'}
                    </button>
                    <button
                      onClick={() => validateAccount(a.id)}
                      disabled={validatingId === a.id}
                      className="px-3 py-1 bg-indigo-700 hover:bg-indigo-600 disabled:opacity-50 text-white rounded text-xs"
                      title="Read-only Zerodha profile/token check. Does not enable LIVE."
                    >
                      {validatingId === a.id ? 'Validating…' : 'Validate'}
                    </button>
                  </>
                )}
                <button
                  onClick={() => startEdit(a)}
                  className="px-3 py-1 bg-gray-700 hover:bg-gray-600 text-white rounded text-xs"
                >
                  Edit
                </button>
                <button
                  onClick={() => deleteAccount(a.id)}
                  className="px-3 py-1 bg-red-700 hover:bg-red-600 text-white rounded text-xs"
                >
                  Delete
                </button>
              </div>
            </div>
          ))}
        </div>

        {/* Account form */}
        {form && (
          <div className="p-4 bg-[#111827] border border-gray-700 rounded-md space-y-4">
            <div className="text-white font-medium">{form.id ? 'Edit Account' : 'New Account'}</div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-sm text-gray-400 mb-1">Broker</label>
                <select
                  className={selectCls}
                  value={form.broker}
                  onChange={(e) => setForm({ ...form, broker: e.target.value as Broker })}
                >
                  {formBrokerOptions().map((b) => (
                    <option key={b} value={b}>{b}</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="block text-sm text-gray-400 mb-1">Account Name</label>
                <input
                  className={inputCls}
                  value={form.accountName}
                  onChange={(e) => setForm({ ...form, accountName: e.target.value })}
                  placeholder="e.g. Primary Zerodha"
                />
              </div>
              <div>
                <label className="block text-sm text-gray-400 mb-1">Client / Account ID</label>
                <input
                  className={inputCls}
                  value={form.clientId}
                  onChange={(e) => setForm({ ...form, clientId: e.target.value })}
                  placeholder="e.g. AB1234"
                />
              </div>
              {/* Token Status is system-owned for ALL brokers — set by
                  validation / login / token flows, never hand-picked. */}
              <div>
                <label className="block text-sm text-gray-400 mb-1">Token Status</label>
                <div className="flex items-center gap-2 mt-1">
                  <span className={`text-sm font-medium ${tokenBadge(form.tokenStatus)}`}>{form.tokenStatus}</span>
                  <span className="text-xs text-gray-500">— updated automatically via Validate / Login / Token flows</span>
                </div>
              </div>
              <div>
                <label className="block text-sm text-gray-400 mb-1">API Key {form.id && <span className="text-gray-600">(blank = keep)</span>}</label>
                <input
                  type="password"
                  className={inputCls}
                  value={form.apiKey}
                  onChange={(e) => setForm({ ...form, apiKey: e.target.value })}
                  placeholder="••••••••"
                  autoComplete="new-password"
                />
              </div>
              <div>
                <label className="block text-sm text-gray-400 mb-1">API Secret {form.id && <span className="text-gray-600">(blank = keep)</span>}</label>
                <input
                  type="password"
                  className={inputCls}
                  value={form.apiSecret}
                  onChange={(e) => setForm({ ...form, apiSecret: e.target.value })}
                  placeholder="••••••••"
                  autoComplete="new-password"
                />
              </div>
            </div>

            <div>
              <label className="block text-sm text-gray-400 mb-2">Roles</label>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                {ROLE_LABELS.map((r) => (
                  <label key={r.key} className="flex items-center gap-2 text-sm text-gray-300">
                    <input
                      type="checkbox"
                      checked={form.roles[r.key]}
                      onChange={(e) => setFormRole(r.key, e.target.checked)}
                      className="rounded border-gray-700 bg-gray-800"
                    />
                    {r.label}
                  </label>
                ))}
              </div>
              <p className="text-xs text-gray-500 mt-1">
                Data roles require FYERS/DHAN; Strategy execution requires ZERODHA. The broker list above
                adjusts to your selected roles.
              </p>
            </div>

            <label className="flex items-center gap-2 text-sm text-gray-300">
              <input
                type="checkbox"
                checked={form.enabled}
                onChange={(e) => setForm({ ...form, enabled: e.target.checked })}
                className="rounded border-gray-700 bg-gray-800"
              />
              Enabled
            </label>

            <div>
              <label className="block text-sm text-gray-400 mb-1">Notes</label>
              <textarea
                className={inputCls}
                rows={2}
                value={form.notes}
                onChange={(e) => setForm({ ...form, notes: e.target.value })}
              />
            </div>

            <div className="flex gap-2">
              <button
                onClick={saveAccount}
                disabled={!form.accountName.trim()}
                className="px-4 py-2 bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white rounded-md text-sm"
              >
                💾 Save Account
              </button>
              <button
                onClick={() => setForm(null)}
                className="px-4 py-2 bg-gray-600 hover:bg-gray-700 text-white rounded-md text-sm"
              >
                Cancel
              </button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
};

export default BrokerRoutingSettings;
