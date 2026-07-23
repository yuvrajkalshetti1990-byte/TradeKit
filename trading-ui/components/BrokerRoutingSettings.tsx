'use client'

import { usePolling } from '@/hooks/usePolling';
import { useAuthRefresh } from '@/providers/AuthProvider';
import { useExecutionMode } from '@/providers/StrategyProvider';
import React, { useCallback, useEffect, useState } from 'react';
import {
  deleteBrokerAccount, getBrokerAccountsRaw, getBrokerRoutingRaw, getExecutionArmRaw,
  getLiveCapabilityRaw, getLiveReadinessRaw, getRoutingReadinessRaw, getSystemInfoRaw,
  getZerodhaLoginUrlRaw, saveBrokerAccount, saveBrokerRouting, setExecutionMode,
  validateBrokerAccount, zerodhaExchangeToken,
} from '@/services/broker';
import {
  chipCls, emptyAccountForm, errMsg, STATUS_STYLE,
  type Account, type AccountForm, type ExecutionArm, type LiveReadinessVerdict,
  type Mode, type OperatorCapability, type PrepStep, type Readiness, type Routing, type SystemInfo,
} from './broker-routing/shared';
import { DataProvidersSection, QtpManualExecutionSection } from './broker-routing/BrokerRoutingSection';
import BrokerReadinessSection from './broker-routing/BrokerReadinessSection';
import BrokerAccountsSection from './broker-routing/BrokerAccountsSection';

/**
 * Phase F decomposition (frontend audit — behavior-preserving only).
 *
 * This component remains the SOLE owner of ALL state, data fetching (loadAll /
 * refreshReadiness / refreshLive), the mount-scoped `usePolling(refreshLive, ...)`
 * readiness poll, and every mutation (routing save, account CRUD, Zerodha
 * login/exchange, execution-mode orchestration). The three sections below
 * (components/broker-routing/*) are pure presentational children — "Accounts",
 * "Routing", and "Readiness" per the audit's naming. Routing is split into TWO
 * render slots (DataProvidersSection + QtpManualExecutionSection) purely to
 * preserve the exact original visual order — the Readiness section sits
 * between them in the existing layout, and this decomposition does not
 * reorder the page. No new provider or polling owner was introduced.
 */
const BrokerRoutingSettings = () => {
  // Refresh /auth/status immediately after a Zerodha token exchange so the connection
  // status reflects at once instead of on the next auth poll.
  const refreshAuth = useAuthRefresh();
  // Phase 2a: preparation[] diagnostics moved here from the dashboard. Sourced from
  // the app-wide execution-mode poll (StrategyProvider) — calling the hook subscribes
  // to that existing poll while this settings tree is mounted; NO new poller is added.
  // Read-only; passed straight to BrokerReadinessSection for display.
  const execModeState = useExecutionMode() as { preparation?: PrepStep[] } | null;
  const preparation = execModeState?.preparation ?? null;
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
        getBrokerRoutingRaw(),
        getBrokerAccountsRaw(),
        getRoutingReadinessRaw(),
        getLiveCapabilityRaw(),
        getLiveReadinessRaw(),
        getSystemInfoRaw(),
        getExecutionArmRaw(),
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
      const res = await getRoutingReadinessRaw();
      if (res.ok) setReadiness((await res.json()).data || null);
    } catch { /* read-only; ignore */ }
  }, []);

  // Refresh ONLY the LIVE readiness verdict + authorization record (read-only).
  const refreshLive = useCallback(async () => {
    try {
      const [liveRes, capRes, sysRes, armRes] = await Promise.all([
        getLiveReadinessRaw(),
        getLiveCapabilityRaw(),
        getSystemInfoRaw(),
        getExecutionArmRaw(),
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
          const res = await getBrokerAccountsRaw();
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
      const res = await getZerodhaLoginUrlRaw(accountId);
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
      const res = await zerodhaExchangeToken(accountId, { callback_id: callbackId });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Token exchange failed');
      const d = json.data;
      refreshAuth();   // reflect Zerodha connection immediately, not on the next poll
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
      const res = await saveBrokerRouting(routing);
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
      const res = await setExecutionMode({ mode, reason: `Operator set execution mode ${mode}`, updatedBy: operator });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || 'Mode change failed');
      const d = json.data;
      // Orchestrator returns its state (selectedMode/status/...). Tolerate the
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

  const openLiveConfirm = () => {
    setSyncSteps(null);
    setShowLiveConfirm(true);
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
      const res = await saveBrokerAccount(payload, form.id || undefined);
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
      const res = await validateBrokerAccount(id);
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
      const res = await deleteBrokerAccount(id);
      if (!res.ok) {
        const json = await res.json();
        throw new Error(json.detail || 'Delete failed');
      }
      await loadAll();
    } catch (e) {
      setAccountMsg(`❌ ${errMsg(e, 'Delete failed')}`);
    }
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

      {routing && (
        <DataProvidersSection
          routing={routing}
          readiness={readiness}
          onSetRoutingField={setRoutingField}
        />
      )}

      {routing && (
        <BrokerReadinessSection
          routing={routing}
          readiness={readiness}
          capability={capability}
          arm={arm}
          liveRdy={liveRdy}
          sysInfo={sysInfo}
          syncSteps={syncSteps}
          showLiveConfirm={showLiveConfirm}
          onOpenLiveConfirm={openLiveConfirm}
          onCancelLiveConfirm={() => setShowLiveConfirm(false)}
          liveSwitchBusy={liveSwitchBusy}
          lastChecked={lastChecked}
          refreshMs={REFRESH_MS}
          onOrchestrateMode={orchestrateMode}
          preparation={preparation}
        />
      )}

      {routing && (
        <QtpManualExecutionSection
          routing={routing}
          readiness={readiness}
          savingRouting={savingRouting}
          routingMsg={routingMsg}
          onSetRoutingField={setRoutingField}
          onSaveRouting={saveRouting}
        />
      )}

      <BrokerAccountsSection
        accounts={accounts}
        form={form}
        setForm={setForm}
        accountMsg={accountMsg}
        validatingId={validatingId}
        loginLoadingId={loginLoadingId}
        exchangingId={exchangingId}
        onStartNew={startNew}
        onStartEdit={startEdit}
        onSaveAccount={saveAccount}
        onValidateAccount={validateAccount}
        onDeleteAccount={deleteAccount}
        onLoginZerodha={loginZerodha}
      />
    </div>
  );
};

export default BrokerRoutingSettings;
