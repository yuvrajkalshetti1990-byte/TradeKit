'use client';

import React, { useEffect, useRef, useState } from 'react';

interface StrategySettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
  defaultTab?: 'inputs' | 'style' | 'visibility' | 'trading';
}

/* ===================== Auto Strike Preview (S3) — read-only types ===================== */
// Mirrors the S1/S2 backend resolver. PREVIEW ONLY — never applied to config/engine.

type StrikeSelectionMode = 'MANUAL' | 'AUTO_PREVIEW';
type ExpiryMode = 'CURRENT_WEEKLY' | 'NEXT_WEEKLY' | 'MONTHLY' | 'CUSTOM';
type ReferenceMode = 'MANUAL' | 'LIVE_QUOTE';
type ValidationStatus = 'PASS' | 'FAIL' | 'BLOCKED';

interface ExpiriesData {
  index: string;
  source: string;
  masterStatus: string;
  rowCount: number | null;
  defaultExpiryMode: string;
  availableExpiries: string[];
  currentWeekly: string | null;
  nextWeekly: string | null;
  monthly: string | null;
  warnings: string[];
}

interface ResolvedStrikeRow {
  label: string;
  role: string;
  strike: number;
  ceSymbol: string | null;
  peSymbol: string | null;
  ceFound: boolean;
  peFound: boolean;
  lotSize: number | null;
  tickSize: number | null;
  expiryInMaster: string | null;
  validationStatus: 'PASS' | 'FAIL';
}

// MC3 — read-only session/holiday eligibility attached to preview responses.
interface SessionEligibility {
  index: string;
  exchange: string;
  sessionState: string;
  isHoliday: boolean | null;
  holidaySourceStatus: string;
  autoStrikeReferenceAllowed: boolean;
  strategyEntryAllowed: boolean;
  openAnchorAllowed: boolean;
  referenceMode: string;
  referenceAllowed: boolean;
  reason: string;
  warnings: string[];
}

interface AutoStrikePreviewData {
  index: string;
  mode: string;
  expiryMode: string;
  expiry: string;
  reference: {
    mode: string;
    price: number;
    referenceTime: string;
    source: string;
    ageSeconds?: number | null;
  };
  atmRule: { atmStep: number; rounding: string; atmStrike: number };
  ladderRule: string;
  resolvedStrikes: ResolvedStrikeRow[];
  validation: {
    totalSymbols: number;
    foundSymbols: number;
    missingSymbols: string[];
    status: 'PASS' | 'FAIL';
  };
  masterStatus: string;
  sessionEligibility?: SessionEligibility;
  warnings: string[];
}

// Success/error envelopes returned by both endpoints.
type ExpiriesResponse =
  | { status: 'success'; data: ExpiriesData }
  | { status: 'error'; errorCode: string; message: string };

type AutoStrikePreviewResponse =
  | { status: 'success'; data: AutoStrikePreviewData }
  | { status: 'error'; errorCode: string; message: string; sessionEligibility?: SessionEligibility };

export default function StrategySettingsModal({
  isOpen,
  onClose,
  defaultTab = 'inputs',
}: StrategySettingsModalProps) {
  /* ================= TAB ================= */
  const [activeTab, setActiveTab] = useState<'inputs' | 'style' | 'visibility' | 'trading'>(
    defaultTab
  );

  /* ================= FORM STATE ================= */
  // Setup: Index & Time
  const [indexSelection, setIndexSelection] = useState('NIFTY');
  const [expiryDate, setExpiryDate] = useState({ dd: '13', mm: '01', yy: '26' });
  const [startDate, setStartDate] = useState({ dd: '30', mm: '12', yy: '2025' });
  const [endDate, setEndDate] = useState({ dd: '31', mm: '12', yy: '2099' });

  // Strike Selection
  const [strikes, setStrikes] = useState([
    { id: 1, enabled: false, chart: false, index: true, price: '25700' },
    { id: 2, enabled: true, chart: false, index: true, price: '25800' },
    { id: 3, enabled: true, chart: false, index: true, price: '25850', atm: true },
    { id: 4, enabled: true, chart: true, index: true, price: '25900' },
    { id: 5, enabled: false, chart: false, index: true, price: '26100' },
  ]);

  /* ===== Auto Strike Preview (S3) — preview-only, never applied ===== */
  const [strikeSelectionMode, setStrikeSelectionMode] = useState<StrikeSelectionMode>('MANUAL');
  const [expiryMode, setExpiryMode] = useState<ExpiryMode>('CURRENT_WEEKLY');
  const [customExpiry, setCustomExpiry] = useState('');
  const [referenceMode, setReferenceMode] = useState<ReferenceMode>('MANUAL');
  const [manualReferencePrice, setManualReferencePrice] = useState('23340');
  const [expiriesData, setExpiriesData] = useState<ExpiriesData | null>(null);
  const [expiriesError, setExpiriesError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<AutoStrikePreviewData | null>(null);
  const [previewError, setPreviewError] = useState<{ code: string; message: string } | null>(null);
  const [sessionElig, setSessionElig] = useState<SessionEligibility | null>(null);
  const [appliedMsg, setAppliedMsg] = useState<string | null>(null);

  // Logic Settings
  const [calcMode, setCalcMode] = useState('Auto');
  const [filterChop, setFilterChop] = useState(true);
  const [chopValue, setChopValue] = useState('61.8');
  const [breakdownWindow, setBreakdownWindow] = useState('0');
  const [useMomentum, setUseMomentum] = useState(true);
  const [useTrend, setUseTrend] = useState(false);
  const [useVwapRev, setUseVwapRev] = useState(false);
  const [minRevSize, setMinRevSize] = useState('5');
  const [restrictVwapScope, setRestrictVwapScope] = useState(false);
  const [vwapScope, setVwapScope] = useState({
    s1: false, s2: false, s3: false, s4: false, s5: false
  });

  // Short Strategy
  const [enableShort, setEnableShort] = useState(true);
  const [shortLots, setShortLots] = useState('2');
  const [shortDays, setShortDays] = useState({
    mon: true, tue: true, wed: true, thu: true, fri: true
  });
  const [maxShortTrades, setMaxShortTrades] = useState('0');
  const [shortStartTime, setShortStartTime] = useState('14:00');
  const [ignoreLogicShort, setIgnoreLogicShort] = useState(false);
  const [restrictShortScope, setRestrictShortScope] = useState(true);
  const [shortScope, setShortScope] = useState({
    s1: false, s2: true, s3: true, s4: true, s5: false
  });
  const [shortTimeExit, setShortTimeExit] = useState(true);
  const [shortExitTime, setShortExitTime] = useState({ h: '14', m: '30' });
  const [shortFixedSl, setShortFixedSl] = useState('0');
  const [shortFixedTgt, setShortFixedTgt] = useState('0');
  const [smartSlDisable, setSmartSlDisable] = useState(true);
  const [smartSlPoints, setSmartSlPoints] = useState('10');
  const [shortTrailingSl, setShortTrailingSl] = useState(false);
  const [shortTrailingAct, setShortTrailingAct] = useState('20');
  const [shortTrailingDist, setShortTrailingDist] = useState('10');

  // Long Strategy
  const [enableLong, setEnableLong] = useState(true);
  const [longLots, setLongLots] = useState('6');
  const [longDays, setLongDays] = useState({
    mon: true, tue: true, wed: true, thu: true, fri: true
  });
  const [maxLongTrades, setMaxLongTrades] = useState('1');
  const [longStartTime, setLongStartTime] = useState('09:15');
  const [ignoreLogicLong, setIgnoreLogicLong] = useState(true);
  const [longAdx, setLongAdx] = useState('20');
  const [longTimeExit, setLongTimeExit] = useState(true);

  // Reset tab when modal opens
  useEffect(() => {
    if (isOpen) {
      setActiveTab(defaultTab);
      fetchConfig();
    }
  }, [isOpen, defaultTab, indexSelection]);

  /* ===== Auto Strike Preview (S3): load expiry list on open / index change ===== */
  // Read-only. Failure here NEVER blocks the modal or the existing Save flow.
  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    // Reset any prior preview when index changes — stale strikes would mislead.
    setPreviewData(null);
    setPreviewError(null);
    setSessionElig(null);
    setAppliedMsg(null);
    (async () => {
      setExpiriesError(null);
      try {
        const res = await fetch(`/api/v1/broker/expiries?index=${indexSelection}`);
        const json: ExpiriesResponse = await res.json();
        if (cancelled) return;
        if (json.status === 'success') {
          setExpiriesData(json.data);
        } else {
          setExpiriesData(null);
          setExpiriesError(json.message || 'Expiry list unavailable.');
        }
      } catch {
        if (cancelled) return;
        setExpiriesData(null);
        setExpiriesError('Expiry list unavailable. Manual strike entry still works.');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isOpen, indexSelection]);

  /* ===== Auto Strike Preview (S3): run preview on button click only ===== */
  // PREVIEW ONLY. Does not touch form.strikes, saved config, engine, or WS.
  const runAutoStrikePreview = async () => {
    setPreviewLoading(true);
    setPreviewError(null);
    setPreviewData(null);
    setSessionElig(null);
    setAppliedMsg(null); // stale "applied" confirmation must not linger across previews
    try {
      const params = new URLSearchParams({
        index: indexSelection,
        expiryMode,
        referenceMode,
        atmStep: '50',
        ladderMode: 'NIFTY_50_ATM_100_LADDER',
      });
      if (expiryMode === 'CUSTOM' && customExpiry) {
        params.set('customExpiry', customExpiry);
      }
      if (referenceMode === 'MANUAL' && manualReferencePrice.trim() !== '') {
        params.set('manualReferencePrice', manualReferencePrice.trim());
      }
      const res = await fetch(`/api/v1/strategy/auto-strikes/preview?${params.toString()}`);
      const json: AutoStrikePreviewResponse = await res.json();
      if (json.status === 'success') {
        setPreviewData(json.data);
        setSessionElig(json.data.sessionEligibility ?? null);
      } else {
        setPreviewError({ code: json.errorCode, message: json.message });
        setSessionElig(json.sessionEligibility ?? null);
      }
    } catch (err) {
      setPreviewError({
        code: 'NETWORK_ERROR',
        message: 'Preview request failed. Check backend connectivity.',
      });
    } finally {
      setPreviewLoading(false);
    }
  };

  /* ===== S4A: is the current preview safe to apply into the form? ===== */
  // Apply only on a clean PASS with exactly S1..S5 numeric strikes + an expiry.
  // FORM-ONLY: this gate never triggers a save, engine call, or hot reload.
  const canApplyPreview = (() => {
    if (!previewData) return false;
    if (previewData.validation.status !== 'PASS') return false;
    if (!previewData.expiry) return false;
    const rows = previewData.resolvedStrikes;
    if (!rows || rows.length !== 5) return false;
    const labelsOk = ['S1', 'S2', 'S3', 'S4', 'S5'].every((l, i) => rows[i]?.label === l);
    if (!labelsOk) return false;
    return rows.every((r) => Number.isFinite(r.strike));
  })();

  /* ===== S4A: apply preview result into the Settings FORM ONLY ===== */
  // Mutates only local form state (strike prices + expiry fields). Does NOT
  // save config, call PUT /strategy/config, restart, or hot-reload the engine.
  // The user must still click the existing Save button to persist.
  const applyAutoStrikesToForm = () => {
    if (!previewData || !canApplyPreview) return;

    // Strike prices: S1..S5 → strikes[0..4]. Preserve enabled/chart/index/atm.
    const newPrices = previewData.resolvedStrikes.map((r) => String(r.strike));
    setStrikes((prev) =>
      prev.map((s, idx) => (idx < newPrices.length ? { ...s, price: newPrices[idx] } : s))
    );

    // Expiry: ISO "2026-06-09" → { dd:"09", mm:"06", yy:"26" }. Leave start/end dates alone.
    const parts = previewData.expiry.split('-'); // [YYYY, MM, DD]
    if (parts.length === 3) {
      const [yyyy, mm, dd] = parts;
      setExpiryDate({
        dd: dd.padStart(2, '0'),
        mm: mm.padStart(2, '0'),
        yy: yyyy.slice(-2),
      });
    }

    setAppliedMsg('Auto strikes applied to form. Review and click Save to update strategy settings.');
  };

  const fetchConfig = async () => {
    try {
      const response = await fetch(`/api/v1/strategy/config?index=${indexSelection}`);
      const result = await response.json();
      if (result.status === 'success' && result.data) {
        const config = result.data;
        
        // Setup
        if (config.index) setIndexSelection(config.index);
        setExpiryDate({ 
          dd: String(config.expiry_dd).padStart(2, '0'), 
          mm: String(config.expiry_mm).padStart(2, '0'), 
          yy: String(config.expiry_yy).padStart(2, '0') 
        });
        setStartDate({ 
          dd: String(config.start_dd).padStart(2, '0'), 
          mm: String(config.start_mm).padStart(2, '0'), 
          yy: String(config.start_yy) 
        });
        setEndDate({ 
          dd: String(config.end_dd).padStart(2, '0'), 
          mm: String(config.end_mm).padStart(2, '0'), 
          yy: String(config.end_yy) 
        });

        // Strikes
        if (config.strikes) {
          setStrikes(config.strikes.map((s: any, idx: number) => ({
            id: idx + 1,
            enabled: s.enabled,
            chart: s.chart,
            index: s.show_index,
            price: String(s.price),
            atm: idx === 2
          })));
        }

        // Logic
        if (config.logic) {
          setCalcMode(config.logic.calcMode || 'Auto');
          setFilterChop(config.logic.filterChop ?? true);
          setChopValue(String(config.logic.chopThreshold || '61.8'));
          setBreakdownWindow(String(config.logic.breakdownWindow || '0'));
          setUseMomentum(config.logic.useMomentum ?? true);
          setUseTrend(config.logic.useTrend ?? false);
          setUseVwapRev(config.logic.useVwapRev ?? false);
          setMinRevSize(String(config.logic.minReversalSize || '5'));
          setRestrictVwapScope(config.logic.restrictVwapScope ?? false);
          if (config.logic.vwapScope) setVwapScope(config.logic.vwapScope);
        }

        // Short
        if (config.short) {
          setEnableShort(config.short.enabled ?? true);
          setShortLots(String(config.short.lots || '2'));
          setMaxShortTrades(String(config.short.maxTrades || '0'));
          setShortStartTime(config.short.startTime || '09:15');
          setIgnoreLogicShort(config.short.ignoreLogic ?? false);
          setRestrictShortScope(config.short.restrictScope ?? true);
          if (config.short.scope) setShortScope(config.short.scope);
          if (config.short.days) setShortDays(config.short.days);
          setShortFixedSl(String(config.short.fixedSL || '0'));
          setShortFixedTgt(String(config.short.fixedTarget || '0'));
          setSmartSlDisable(config.short.smartSlDisable ?? true);
          setSmartSlPoints(String(config.short.smartSlPoints || '10'));
          if (config.short.trailingSL) {
            setShortTrailingSl(config.short.trailingSL.enabled ?? false);
            setShortTrailingAct(String(config.short.trailingSL.activation || '20'));
            setShortTrailingDist(String(config.short.trailingSL.distance || '10'));
          }
          if (config.short.timeExit) {
            setShortTimeExit(config.short.timeExit.enabled ?? true);
            setShortExitTime({ 
              h: String(config.short.timeExit.hour).padStart(2, '0'), 
              m: String(config.short.timeExit.minute).padStart(2, '0') 
            });
          }
        }

        // Long
        if (config.long) {
          setEnableLong(config.long.enabled ?? true);
          setLongLots(String(config.long.lots || '6'));
          setMaxLongTrades(String(config.long.maxTrades || '1'));
          setLongStartTime(config.long.startTime || '09:30');
          setIgnoreLogicLong(config.long.ignoreLogic ?? true);
          setLongAdx(String(config.long.adxThreshold || '20'));
          setRestrictLongScope(config.long.restrictScope ?? true);
          if (config.long.scope) setLongScope(config.long.scope);
          if (config.long.days) setLongDays(config.long.days);
          setLongFixedSl(String(config.long.fixedSL || '0'));
          setLongFixedTgt(String(config.long.fixedTarget || '0'));
          if (config.long.trailingSL) {
            setLongTrailingSl(config.long.trailingSL.enabled ?? false);
            setLongTrailingAct(String(config.long.trailingSL.activation || '15'));
            setLongTrailingDist(String(config.long.trailingSL.distance || '10'));
          }
          if (config.long.timeExit) {
            setLongTimeExit(config.long.timeExit.enabled ?? true);
            setLongExitTime({ 
              h: String(config.long.timeExit.hour).padStart(2, '0'), 
              m: String(config.long.timeExit.minute).padStart(2, '0') 
            });
          }
        }

        // Visuals
        if (config.visuals) {
          setShowSuperTrend(config.visuals.showSupertrend ?? false);
          setShowEma20(config.visuals.showEma20 ?? true);
          setEmaPeriod(String(config.visuals.emaPeriod ?? 20));
          setShowVwap(config.visuals.showVwap ?? true);
          setShowVwma(config.visuals.showVwma ?? true);
          setVwmaLength(String(config.visuals.vwmaLength ?? 35));
        }

        // Capital — reload the persisted Initial Capital baseline.
        // maxCapitalPerTrade / riskPercentage are intentionally NOT loaded:
        // they are not consumed by the engine (position size is by Lots) and
        // are shown disabled, so loading them would imply functionality.
        if (config.initialCapital !== undefined && config.initialCapital !== null) {
          setInitialCapital(String(config.initialCapital));
        }
      }
    } catch (err) {
      console.error('Error fetching config:', err);
    }
  };

  const [longExitTime, setLongExitTime] = useState({ h: '15', m: '10' });
  const [restrictLongScope, setRestrictLongScope] = useState(true);
  const [longScope, setLongScope] = useState({
    s1: false, s2: true, s3: false, s4: true, s5: false
  });
  const [longFixedSl, setLongFixedSl] = useState('0');
  const [longFixedTgt, setLongFixedTgt] = useState('0');
  const [longTrailingSl, setLongTrailingSl] = useState(false);
  const [longTrailingAct, setLongTrailingAct] = useState('15');
  const [longTrailingDist, setLongTrailingDist] = useState('10');

  // Visuals
  const [mainTable, setMainTable] = useState('Hide');
  const [pnlTable, setPnlTable] = useState('Bottom');
  const [showRegime, setShowRegime] = useState(true);
  const [showIndReg, setShowIndReg] = useState(true);
  const [showTMode, setShowTMode] = useState(true);
  const [showTType, setShowTType] = useState(true);
  const [showSuperTrend, setShowSuperTrend] = useState(false);
  const [superTrendFactor, setSuperTrendFactor] = useState('3');
  const [superTrendPeriod, setSuperTrendPeriod] = useState('10');
  const [showEma20, setShowEma20] = useState(true);
  const [emaPeriod, setEmaPeriod] = useState('20');
  const [showVwap, setShowVwap] = useState(true);
  const [showVwma, setShowVwma] = useState(true);
  const [vwmaLength, setVwmaLength] = useState('35');
  const [showMomLabels, setShowMomLabels] = useState(false);
  const [showDirLabels, setShowDirLabels] = useState(false);

  // Strategy Tag
  const [strategyTag, setStrategyTag] = useState('Yuvi-N-Short/Long');
  const [strategyTagColor, setStrategyTagColor] = useState('#3b82f6');

  // Strategy Lag
  const [strategyLagValue, setStrategyLagValue] = useState('0');
  const [lagMode, setLagMode] = useState('Auto');

  // Capital
  const [initialCapital, setInitialCapital] = useState('100000');
  // maxCapitalPerTrade / riskPercentage are display-only (disabled): the engine
  // does not consume them (position size is by Lots), so no setters are wired.
  const [maxCapitalPerTrade] = useState('10000');
  const [riskPercentage] = useState('2');

  const [isSaving, setIsSaving] = useState(false);

  const handleSave = async () => {
    setIsSaving(true);
    const config = {
      index: indexSelection,
      expiry_dd: parseInt(expiryDate.dd),
      expiry_mm: parseInt(expiryDate.mm),
      expiry_yy: parseInt(expiryDate.yy),
      start_dd: parseInt(startDate.dd),
      start_mm: parseInt(startDate.mm),
      start_yy: parseInt(startDate.yy),
      end_dd: parseInt(endDate.dd),
      end_mm: parseInt(endDate.mm),
      end_yy: parseInt(endDate.yy),
      strikes: strikes.map(s => ({
        label: `S${s.id}`,
        enabled: s.enabled,
        chart: s.chart,
        show_index: s.index,
        price: parseFloat(s.price) || 0
      })),
      logic: {
        calcMode: calcMode,
        filterChop: filterChop,
        chopThreshold: parseFloat(chopValue) || 0,
        breakdownWindow: parseInt(breakdownWindow) || 0,
        useMomentum: useMomentum,
        useTrend: useTrend,
        useVwapRev: useVwapRev,
        minReversalSize: parseFloat(minRevSize) || 0,
        restrictVwapScope: restrictVwapScope,
        vwapScope: vwapScope
      },
      short: {
        enabled: enableShort,
        lots: parseInt(shortLots) || 0,
        maxTrades: parseInt(maxShortTrades) || 0,
        startTime: shortStartTime,
        ignoreLogic: ignoreLogicShort,
        restrictScope: restrictShortScope,
        scope: shortScope,
        days: shortDays,
        fixedSL: parseFloat(shortFixedSl) || 0,
        fixedTarget: parseFloat(shortFixedTgt) || 0,
        smartSlDisable: smartSlDisable,
        smartSlPoints: parseFloat(smartSlPoints) || 0,
        trailingSL: {
          enabled: shortTrailingSl,
          activation: parseFloat(shortTrailingAct) || 0,
          distance: parseFloat(shortTrailingDist) || 0
        },
        timeExit: {
          enabled: shortTimeExit,
          hour: parseInt(shortExitTime.h) || 0,
          minute: parseInt(shortExitTime.m) || 0
        }
      },
      long: {
        enabled: enableLong,
        lots: parseInt(longLots) || 0,
        maxTrades: parseInt(maxLongTrades) || 0,
        startTime: longStartTime,
        ignoreLogic: ignoreLogicLong,
        adxThreshold: parseFloat(longAdx) || 0,
        strictEntry: true,
        restrictScope: restrictLongScope,
        scope: longScope,
        days: longDays,
        fixedSL: parseFloat(longFixedSl) || 0,
        fixedTarget: parseFloat(longFixedTgt) || 0,
        trailingSL: {
          enabled: longTrailingSl,
          activation: parseFloat(longTrailingAct) || 0,
          distance: parseFloat(longTrailingDist) || 0
        },
        timeExit: {
          enabled: longTimeExit,
          hour: parseInt(longExitTime.h) || 0,
          minute: parseInt(longExitTime.m) || 0
        }
      },
      visuals: {
        mainTable: mainTable,
        pnlTable: pnlTable,
        showRegime: showRegime,
        showIndReg: showIndReg,
        showTMode: showTMode,
        showTType: showTType,
        showSupertrend: showSuperTrend,
        supertrendFactor: parseFloat(superTrendFactor) || 3,
        supertrendPeriod: parseInt(superTrendPeriod) || 10,
        showEma20: showEma20,
        emaPeriod: parseInt(emaPeriod) || 20,
        showVwap: showVwap,
        showVwma: showVwma,
        vwmaLength: parseInt(vwmaLength) || 35,
        showMomentumLabels: showMomLabels,
        showDirectionalLabels: showDirLabels,
      },
      strategyTag: strategyTag,
      tradingMode: 'live', // Use 'live' to match engine expectation for actual integration
      initialCapital: parseFloat(initialCapital) || 100000,
      maxCapitalPerTrade: parseFloat(maxCapitalPerTrade) || 10000,
      riskPercentage: parseFloat(riskPercentage) || 2
    };

    try {
      const response = await fetch('/api/v1/strategy/config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ config })
      });
      
      // Backend returns HTTP 200 with `status:"error"` for B1 active-trade blocks
      // and for B2 hot-reload failures. Treat those as failures and surface the message.
      const body = await response.json().catch(() => ({}));
      if (response.ok && body?.status !== 'error') {
        // Phase B2/B4 — surface hot-reload vs full-restart in the success toast.
        const data = body?.data || {};
        const hotReload = data.hotReloadApplied === true;
        const restarted = data.engineRestarted === true;
        const warmupPending = data.strategyWarmupPending === true;
        let msg = '✅ Strategy settings saved and applied!';
        if (hotReload) {
          msg = `✅ Config hot-reloaded. Market data resubscribed (${data.subscribedSymbols ?? '?'} symbols).` +
            (warmupPending ? ' Strategy warmup running in background.' : '');
        } else if (restarted) {
          msg = '✅ Config saved. Engine restarted.';
        } else if (body?.data?.message) {
          msg = `✅ ${body.data.message}`;
        }
        alert(msg);
        onClose();
      } else {
        // Either HTTP error or HTTP 200 + status:"error" (B1 block / B2 hot-reload failure).
        const code = body?.code ? ` [${body.code}]` : '';
        const reason = body?.message || body?.detail || 'Unknown error';
        alert(`❌ Settings save blocked${code}: ${reason}`);
      }
    } catch (err) {
      alert(`❌ Error connecting to backend: ${err}`);
    } finally {
      setIsSaving(false);
    }
  };

  /* ================= WINDOW STATE ================= */
  const [pos, setPos] = useState({ x: 0, y: 0 });
  const [size, setSize] = useState({ width: 900, height: 700 });
  const [isMobile, setIsMobile] = useState(false);

  const [dragging, setDragging] = useState(false);
  const [resizing, setResizing] = useState<
    'left' | 'right' | 'top' | 'bottom' | null
  >(null);

  const startMouse = useRef({ x: 0, y: 0 });
  const startPos = useRef({ x: 0, y: 0 });
  const startSize = useRef({ width: 0, height: 0 });

  const MIN_W = 600;
  const MIN_H = 400;

  /* ================= CENTER ================= */
  useEffect(() => {
    if (!isOpen) return;
    const mobile = window.innerWidth < 768;
    setIsMobile(mobile);
    if (mobile) {
      setPos({ x: 0, y: 0 });
      setSize({ width: window.innerWidth, height: window.innerHeight });
    } else {
      setPos({
        x: (window.innerWidth - size.width) / 2,
        y: (window.innerHeight - size.height) / 2,
      });
    }
  }, [isOpen]);

  /* ================= ESC ================= */
  useEffect(() => {
    if (!isOpen) return;
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    window.addEventListener('keydown', esc);
    return () => window.removeEventListener('keydown', esc);
  }, [isOpen, onClose]);

  /* ================= DRAG ================= */
  const startDrag = (e: React.MouseEvent) => {
    setDragging(true);
    startMouse.current = { x: e.clientX, y: e.clientY };
    startPos.current = pos;
  };

  /* ================= RESIZE ================= */
  const startResize = (
    dir: 'left' | 'right' | 'top' | 'bottom',
    e: React.MouseEvent
  ) => {
    e.stopPropagation();
    setResizing(dir);
    startMouse.current = { x: e.clientX, y: e.clientY };
    startPos.current = pos;
    startSize.current = size;
  };

  /* ================= MOVE / RESIZE ================= */
  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      const dx = e.clientX - startMouse.current.x;
      const dy = e.clientY - startMouse.current.y;

      if (dragging) {
        setPos({
          x: startPos.current.x + dx,
          y: startPos.current.y + dy,
        });
      }

      if (resizing === 'right') {
        const w = startSize.current.width + dx;
        if (w >= MIN_W) setSize((s) => ({ ...s, width: w }));
      }

      if (resizing === 'left') {
        const w = startSize.current.width - dx;
        if (w >= MIN_W) {
          setSize((s) => ({ ...s, width: w }));
          setPos((p) => ({ ...p, x: startPos.current.x + dx }));
        }
      }

      if (resizing === 'bottom') {
        const h = startSize.current.height + dy;
        if (h >= MIN_H) setSize((s) => ({ ...s, height: h }));
      }

      if (resizing === 'top') {
        const h = startSize.current.height - dy;
        if (h >= MIN_H) {
          setSize((s) => ({ ...s, height: h }));
          setPos((p) => ({ ...p, y: startPos.current.y + dy }));
        }
      }
    };

    const stop = () => {
      setDragging(false);
      setResizing(null);
    };

    if (dragging || resizing) {
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', stop);
    }

    return () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', stop);
    };
  }, [dragging, resizing]);

  if (!isOpen) return null;

  /* ================= RENDER ================= */
  return (
    <>
      {/* OVERLAY */}
      <div
        className="fixed inset-0 bg-black/60 z-[9998]"
        onClick={onClose}
      />

      {/* MODAL */}
      <div
        className={`fixed z-[9999] bg-[#1e222d] border border-[#2a2e39] shadow-xl flex flex-col text-[#d1d4dc] text-sm ${isMobile ? 'rounded-none' : 'rounded-lg'}`}
        style={isMobile
          ? { top: 0, right: 0, bottom: 0, left: 0 }
          : { left: pos.x, top: pos.y, width: size.width, height: size.height }
        }
      >
        {/* HEADER */}
        <div
          onMouseDown={isMobile ? undefined : startDrag}
          className={`flex-shrink-0 flex items-center justify-between p-4 border-b border-[#2a2e39] select-none ${isMobile ? '' : 'cursor-move'}`}
        >
          <h2 className="text-lg font-medium text-white">
            Yuvi-N-Short/Long (MasterV6)-Final
          </h2>
          <button onClick={onClose} className="text-gray-400 hover:text-white">
            ✕
          </button>
        </div>

        {/* TABS */}
        <div className="flex-shrink-0 flex gap-4 sm:gap-6 px-4 py-2 border-b border-[#2a2e39] overflow-x-auto">
          {['inputs', 'style', 'visibility', 'trading'].map((t) => (
            <button
              key={t}
              onClick={() => setActiveTab(t as any)}
              className={`pb-2 ${
                activeTab === t
                  ? 'text-white border-b-2 border-white'
                  : 'text-[#787b86] hover:text-white'
              }`}
            >
              {t === 'trading' ? '⚡ Trading' : t.charAt(0).toUpperCase() + t.slice(1)}
            </button>
          ))}
        </div>

        {/* LEFT / RIGHT / TOP / BOTTOM RESIZE — desktop only */}
        {!isMobile && <>
          <div
            className="absolute left-0 top-0 h-full w-2 cursor-ew-resize"
            onMouseDown={(e) => startResize('left', e)}
          />
          <div
            className="absolute right-0 top-0 h-full w-2 cursor-ew-resize"
            onMouseDown={(e) => startResize('right', e)}
          />
          <div
            className="absolute top-0 left-0 w-full h-2 cursor-ns-resize"
            onMouseDown={(e) => startResize('top', e)}
          />
          <div
            className="absolute bottom-0 left-0 w-full h-2 cursor-ns-resize"
            onMouseDown={(e) => startResize('bottom', e)}
          />
        </>}

        {/* ✅ SCROLLABLE CONTENT */}
        <div className="flex-1 overflow-y-auto px-4 py-4 space-y-6">
          {activeTab === 'inputs' && (
            <>
              {/* ========== 1. SETUP: INDEX & TIME ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 1. SETUP: INDEX & TIME ==========
                </div>
                
                <div className="space-y-4">
                  {/* Index Selection */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[120px]">Index Selection</label>
                    <select 
                      value={indexSelection} 
                      onChange={(e) => setIndexSelection(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[80px]"
                    >
                      <option>NIFTY</option>
                      <option>BANKNIFTY</option>
                    </select>
                  </div>

                  {/* Expiry Date */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[120px]">Expiry Date</label>
                    <input
                      type="text"
                      value={expiryDate.dd}
                      onChange={(e) => setExpiryDate({...expiryDate, dd: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                      placeholder="DD"
                    />
                    <span className="text-[#787b86]">-</span>
                    <input
                      type="text"
                      value={expiryDate.mm}
                      onChange={(e) => setExpiryDate({...expiryDate, mm: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                      placeholder="MM"
                    />
                    <span className="text-[#787b86]">-</span>
                    <input
                      type="text"
                      value={expiryDate.yy}
                      onChange={(e) => setExpiryDate({...expiryDate, yy: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                      placeholder="YY"
                    />
                  </div>
                </div>
              </div>

              {/* ========== 2. STRIKE SELECTION (MASTER) ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 2. STRIKE SELECTION (MASTER) ==========
                </div>
                
                <div className="space-y-2">
                  {strikes.map((strike, idx) => (
                    <div key={strike.id} className="flex items-center gap-3">
                      <input 
                        type="checkbox" 
                        checked={strike.enabled}
                        onChange={(e) => {
                          const newStrikes = [...strikes];
                          newStrikes[idx].enabled = e.target.checked;
                          setStrikes(newStrikes);
                        }}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc] min-w-[20px]">En</label>
                      
                      <input 
                        type="checkbox" 
                        checked={strike.chart}
                        onChange={(e) => {
                          const newStrikes = [...strikes];
                          newStrikes[idx].chart = e.target.checked;
                          setStrikes(newStrikes);
                        }}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc] min-w-[35px]">Chart</label>
                      
                      <input 
                        type="checkbox" 
                        checked={strike.index}
                        onChange={(e) => {
                          const newStrikes = [...strikes];
                          newStrikes[idx].index = e.target.checked;
                          setStrikes(newStrikes);
                        }}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc] min-w-[30px]">Ind</label>
                      
                      <label className="text-[#d1d4dc] min-w-[50px]">
                        Strike {strike.id} {strike.atm ? '(ATM)' : ''}
                      </label>
                      
                      <input 
                        type="text" 
                        value={strike.price}
                        onChange={(e) => {
                          const newStrikes = [...strikes];
                          newStrikes[idx].price = e.target.value;
                          setStrikes(newStrikes);
                        }}
                        className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                      />
                    </div>
                  ))}
                </div>
              </div>

              {/* ========== 2b. AUTO STRIKE PREVIEW (S3 — preview only) ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-2">
                  ========== AUTO STRIKE PREVIEW ==========
                </div>

                {/* Disclaimer */}
                <div className="mb-3 text-[11px] text-amber-300/90 bg-amber-500/10 border border-amber-500/30 rounded px-3 py-2">
                  Preview only. These strikes are <strong>not</strong> applied to the running
                  engine or saved settings.
                </div>

                {expiriesError && (
                  <div className="mb-3 text-[11px] text-yellow-300 bg-yellow-500/10 border border-yellow-500/30 rounded px-3 py-2">
                    Expiry list unavailable. Manual strike entry still works.
                  </div>
                )}

                {/* EXP-ROLL follow-up: surface backend expiry warnings (e.g.
                    STALE_MASTER_SUSPECTED) so a stale symbol master can never
                    silently misreport the current weekly. */}
                {expiriesData && expiriesData.warnings && expiriesData.warnings.length > 0 && (
                  <div className="mb-3 text-[11px] text-red-300 bg-red-500/10 border border-red-500/30 rounded px-3 py-2">
                    {expiriesData.warnings.join(' · ')}
                  </div>
                )}

                <div className="space-y-3">
                  {/* Strike Selection Mode */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[150px]">Strike Selection Mode</label>
                    <select
                      value={strikeSelectionMode}
                      onChange={(e) => setStrikeSelectionMode(e.target.value as StrikeSelectionMode)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
                    >
                      <option value="MANUAL">Manual</option>
                      <option value="AUTO_PREVIEW">Auto Moneyness Preview</option>
                    </select>
                  </div>

                  {strikeSelectionMode === 'AUTO_PREVIEW' && (
                    <>
                      {/* Expiry Mode */}
                      <div className="flex items-center gap-3">
                        <label className="text-[#d1d4dc] min-w-[150px]">Expiry Mode</label>
                        <select
                          value={expiryMode}
                          onChange={(e) => setExpiryMode(e.target.value as ExpiryMode)}
                          className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
                        >
                          <option value="CURRENT_WEEKLY">
                            Current Weekly{expiriesData?.currentWeekly ? ` — ${expiriesData.currentWeekly}` : ''}
                          </option>
                          <option value="NEXT_WEEKLY">
                            Next Weekly{expiriesData?.nextWeekly ? ` — ${expiriesData.nextWeekly}` : ''}
                          </option>
                          <option value="MONTHLY">
                            Monthly{expiriesData?.monthly ? ` — ${expiriesData.monthly}` : ''}
                          </option>
                          <option value="CUSTOM">Custom</option>
                        </select>
                      </div>

                      {/* Custom Expiry — only when CUSTOM */}
                      {expiryMode === 'CUSTOM' && (
                        <div className="flex items-center gap-3">
                          <label className="text-[#d1d4dc] min-w-[150px]">Custom Expiry</label>
                          {expiriesData?.availableExpiries?.length ? (
                            <select
                              value={customExpiry}
                              onChange={(e) => setCustomExpiry(e.target.value)}
                              className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
                            >
                              <option value="">Select expiry…</option>
                              {expiriesData.availableExpiries.map((d) => (
                                <option key={d} value={d}>{d}</option>
                              ))}
                            </select>
                          ) : (
                            <input
                              type="date"
                              value={customExpiry}
                              onChange={(e) => setCustomExpiry(e.target.value)}
                              className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
                            />
                          )}
                        </div>
                      )}

                      {/* Reference Mode */}
                      <div className="flex items-center gap-3">
                        <label className="text-[#d1d4dc] min-w-[150px]">Reference Mode</label>
                        <select
                          value={referenceMode}
                          onChange={(e) => setReferenceMode(e.target.value as ReferenceMode)}
                          className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
                        >
                          <option value="MANUAL">Manual</option>
                          <option value="LIVE_QUOTE">Live Quote</option>
                        </select>
                      </div>

                      {/* Manual Reference Price — only when MANUAL */}
                      {referenceMode === 'MANUAL' && (
                        <div className="flex items-start gap-3">
                          <label className="text-[#d1d4dc] min-w-[150px] pt-1">Manual Reference Price</label>
                          <div>
                            <input
                              type="number"
                              value={manualReferencePrice}
                              onChange={(e) => setManualReferencePrice(e.target.value)}
                              className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-32"
                              placeholder="23340"
                            />
                            <div className="text-[10px] text-[#787b86] mt-1">
                              Example: 23340 resolves ATM 23350.
                            </div>
                          </div>
                        </div>
                      )}

                      {/* Preview button */}
                      <div className="flex items-center gap-3 pt-1">
                        <button
                          type="button"
                          onClick={runAutoStrikePreview}
                          disabled={previewLoading}
                          className="bg-blue-600 hover:bg-blue-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium rounded px-4 py-1.5"
                        >
                          {previewLoading ? 'Previewing…' : 'Preview Auto Strikes'}
                        </button>
                        <button
                          type="button"
                          onClick={applyAutoStrikesToForm}
                          disabled={!canApplyPreview}
                          title={
                            canApplyPreview
                              ? 'Copy previewed strikes + expiry into the form (does not save)'
                              : 'Run a preview with all CE/PE symbols found (PASS) to enable'
                          }
                          className="bg-emerald-600 hover:bg-emerald-500 disabled:bg-transparent disabled:border disabled:border-[#3a3e49] disabled:text-[#787b86] disabled:cursor-not-allowed text-white text-sm font-medium rounded px-4 py-1.5"
                        >
                          Apply to Settings
                        </button>
                      </div>

                      {/* MC3 — Session/holiday eligibility status block */}
                      {sessionElig && (
                        <div
                          className={`text-[11px] rounded px-3 py-2 border ${
                            sessionElig.referenceAllowed
                              ? 'text-emerald-300 bg-emerald-500/10 border-emerald-500/30'
                              : 'text-amber-300 bg-amber-500/10 border-amber-500/30'
                          }`}
                        >
                          <div className="font-medium mb-1">
                            {(() => {
                              switch (sessionElig.sessionState) {
                                case 'PRE_OPEN_REFERENCE':
                                  return 'Reference window open. Auto-strike reference is allowed.';
                                case 'PRE_OPEN_COLLECTION':
                                  return 'Waiting for reference window. Preview is manual/test only until 09:08.';
                                case 'NORMAL_OPEN':
                                  return 'Normal market session. Reference capture is allowed, but engine may already be running.';
                                case 'HOLIDAY':
                                  return 'Exchange holiday. Auto-strike reference should not be used for live workflow.';
                                case 'CLOSED':
                                case 'POST_CLOSE':
                                  return 'Market session is closed. Manual preview is allowed for testing only.';
                                default:
                                  return `Session: ${sessionElig.sessionState}`;
                              }
                            })()}
                          </div>
                          <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-[#9aa0aa]">
                            <span>Session: <strong className="text-[#d1d4dc]">{sessionElig.sessionState}</strong></span>
                            <span>Exchange: {sessionElig.exchange}</span>
                            <span>Ref allowed: <strong>{sessionElig.referenceAllowed ? 'YES' : 'NO'}</strong></span>
                            <span>Holiday src: {sessionElig.holidaySourceStatus}</span>
                            <span>Reason: {sessionElig.reason}</span>
                          </div>
                          {sessionElig.holidaySourceStatus !== 'AVAILABLE' && (
                            <div className="mt-1 text-amber-400">
                              BSE holiday calendar missing. {sessionElig.index} session eligibility is incomplete.
                            </div>
                          )}
                          {sessionElig.warnings.length > 0 && (
                            <div className="mt-1 text-[10px] text-amber-400/90">
                              {sessionElig.warnings.join(' · ')}
                            </div>
                          )}
                        </div>
                      )}

                      {/* Apply confirmation — form-only, NOT saved */}
                      {appliedMsg && (
                        <div className="text-[12px] text-emerald-300 bg-emerald-500/10 border border-emerald-500/30 rounded px-3 py-2">
                          {appliedMsg}
                          {sessionElig && !sessionElig.referenceAllowed && (
                            <div className="mt-1 text-amber-300">
                              Applied strikes are from manual/test preview. Review before Save.
                            </div>
                          )}
                        </div>
                      )}

                      {/* Error display */}
                      {previewError && (
                        <div className="text-[12px] text-red-300 bg-red-500/10 border border-red-500/30 rounded px-3 py-2">
                          {previewError.code === 'REFERENCE_PRICE_UNAVAILABLE' ||
                          previewError.code === 'REFERENCE_PRICE_STALE' ? (
                            <span>
                              Live quote reference unavailable or stale. Use Manual reference mode
                              or retry during market hours.
                            </span>
                          ) : (
                            <span>
                              <strong>{previewError.code}</strong>: {previewError.message}
                            </span>
                          )}
                        </div>
                      )}

                      {/* Preview result */}
                      {previewData && (
                        <div className="border border-[#3a3e49] rounded p-3 bg-[#1a1d26] space-y-3">
                          {/* Summary */}
                          <div className="flex flex-wrap gap-x-6 gap-y-1 text-[12px] text-[#d1d4dc]">
                            <span>Reference: <strong>{previewData.reference.price}</strong></span>
                            <span>Mode: {previewData.reference.mode}</span>
                            <span className="text-[#787b86]">{previewData.reference.source}</span>
                            <span>Expiry: <strong>{previewData.expiry}</strong></span>
                            <span>ATM: <strong>{previewData.atmRule.atmStrike}</strong></span>
                            <span>
                              Status:{' '}
                              <strong
                                className={
                                  previewData.validation.status === 'PASS'
                                    ? 'text-green-400'
                                    : 'text-red-400'
                                }
                              >
                                {previewData.validation.status}
                              </strong>
                            </span>
                          </div>

                          {/* PASS / FAIL banner */}
                          {previewData.validation.status === 'PASS' ? (
                            <div className="text-[12px] text-green-400">
                              ✓ All CE/PE symbols found ({previewData.validation.foundSymbols}/
                              {previewData.validation.totalSymbols}).
                            </div>
                          ) : (
                            <div className="text-[12px] text-red-300">
                              ✗ Missing symbols: {previewData.validation.missingSymbols.join(', ') || '—'}
                            </div>
                          )}

                          {/* Resolved strikes table */}
                          <div className="overflow-x-auto">
                            <table className="w-full text-[11px] text-left border-collapse">
                              <thead>
                                <tr className="text-[#787b86] border-b border-[#3a3e49]">
                                  <th className="py-1 pr-3">Label</th>
                                  <th className="py-1 pr-3">Role</th>
                                  <th className="py-1 pr-3">Strike</th>
                                  <th className="py-1 pr-3">CE Symbol</th>
                                  <th className="py-1 pr-3">CE</th>
                                  <th className="py-1 pr-3">PE Symbol</th>
                                  <th className="py-1 pr-3">PE</th>
                                  <th className="py-1 pr-3">Status</th>
                                </tr>
                              </thead>
                              <tbody>
                                {previewData.resolvedStrikes.map((row) => (
                                  <tr key={row.label} className="border-b border-[#2a2e39] text-[#d1d4dc]">
                                    <td className="py-1 pr-3">{row.label}</td>
                                    <td className="py-1 pr-3">{row.role}</td>
                                    <td className="py-1 pr-3 font-medium">{row.strike}</td>
                                    <td className="py-1 pr-3 font-mono text-[10px]">{row.ceSymbol}</td>
                                    <td className="py-1 pr-3">
                                      {row.ceFound ? <span className="text-green-400">✓</span> : <span className="text-red-400">✗</span>}
                                    </td>
                                    <td className="py-1 pr-3 font-mono text-[10px]">{row.peSymbol}</td>
                                    <td className="py-1 pr-3">
                                      {row.peFound ? <span className="text-green-400">✓</span> : <span className="text-red-400">✗</span>}
                                    </td>
                                    <td className="py-1 pr-3">
                                      <span className={row.validationStatus === 'PASS' ? 'text-green-400' : 'text-red-400'}>
                                        {row.validationStatus}
                                      </span>
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>

                          {/* Warnings */}
                          {previewData.warnings.length > 0 && (
                            <div className="text-[11px] text-yellow-300">
                              {previewData.warnings.map((w, i) => (
                                <div key={i}>⚠ {w}</div>
                              ))}
                            </div>
                          )}
                        </div>
                      )}
                    </>
                  )}
                </div>
              </div>

              {/* ========== 3. LOGIC SETTINGS ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 3. LOGIC SETTINGS ==========
                </div>
                
                <div className="space-y-4">
                  {/* Calc Mode */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[120px]">Calc Mode</label>
                    <select 
                      value={calcMode} 
                      onChange={(e) => setCalcMode(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
                    >
                      <option>Auto</option>
                      <option>Strict</option>
                      <option>Simple</option>
                    </select>
                    
                    <input 
                      type="checkbox" 
                      checked={filterChop}
                      onChange={(e) => setFilterChop(e.target.checked)}
                      className="w-4 h-4 ml-6"
                    />
                    <label className="text-[#d1d4dc]">Filter Chop &gt;</label>
                    <input 
                      type="text" 
                      value={chopValue}
                      onChange={(e) => setChopValue(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Breakdown Window */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[120px]">Breakdown Window</label>
                    <input 
                      type="text" 
                      value={breakdownWindow}
                      onChange={(e) => setBreakdownWindow(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Toggles */}
                  <div className="flex items-center gap-6">
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={useMomentum}
                        onChange={(e) => setUseMomentum(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Use Momentum</label>
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={useTrend}
                        onChange={(e) => setUseTrend(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Use Trend</label>
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={useVwapRev}
                        onChange={(e) => setUseVwapRev(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Use VWAP Rev</label>
                    </div>
                  </div>

                  {/* Min Reversal Size */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[120px]">Min Rev Size</label>
                    <input 
                      type="text" 
                      value={minRevSize}
                      onChange={(e) => setMinRevSize(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* VWAP Scope */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={restrictVwapScope}
                      onChange={(e) => setRestrictVwapScope(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[120px]">Restrict VWAP Scope?</label>
                    
                    {['s1', 's2', 's3', 's4', 's5'].map((scope) => (
                      <div key={scope} className="flex items-center gap-1">
                        <input 
                          type="checkbox" 
                          checked={vwapScope[scope as keyof typeof vwapScope]}
                          onChange={(e) => setVwapScope({...vwapScope, [scope]: e.target.checked})}
                          className="w-4 h-4"
                        />
                        <label className="text-[#d1d4dc] text-xs">{scope.toUpperCase()}</label>
                      </div>
                    ))}
                  </div>
                </div>
              </div>

              {/* ========== 4. SHORT STRATEGY ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 4. SHORT STRATEGY ==========
                </div>
                
                <div className="space-y-4">
                  {/* Enable Short */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={enableShort}
                      onChange={(e) => setEnableShort(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[100px]">Enable Short</label>
                    <label className="text-[#d1d4dc] min-w-[40px]">Lots</label>
                    <input 
                      type="text" 
                      value={shortLots}
                      onChange={(e) => setShortLots(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Short Days Selection */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[100px]">Trade Days</label>
                    {(['mon', 'tue', 'wed', 'thu', 'fri'] as const).map((day) => (
                      <label key={day} className="flex items-center gap-1 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={shortDays[day]}
                          onChange={(e) => setShortDays({ ...shortDays, [day]: e.target.checked })}
                          className="w-4 h-4"
                        />
                        <span className="text-[#d1d4dc] text-sm capitalize">{day}</span>
                      </label>
                    ))}
                  </div>

                  {/* Max Trades */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[140px]">Max Short Trades (0=Unl.)</label>
                    <input 
                      type="text" 
                      value={maxShortTrades}
                      onChange={(e) => setMaxShortTrades(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Start Time Box & Ignore Logic */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[100px]">Short Start Time</label>
                    <input 
                      type="text" 
                      value={shortStartTime}
                      onChange={(e) => setShortStartTime(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-28"
                      placeholder="HH:MM"
                    />
                    <input 
                      type="checkbox" 
                      checked={ignoreLogicShort}
                      onChange={(e) => setIgnoreLogicShort(e.target.checked)}
                      className="w-4 h-4 ml-4"
                    />
                    <label className="text-[#d1d4dc]">Ignore logic - Consider start time</label>
                  </div>

                  {/* Restrict Scope */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={restrictShortScope}
                      onChange={(e) => setRestrictShortScope(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[100px]">Restrict Scope?</label>
                    
                    {['s1', 's2', 's3', 's4', 's5'].map((scope) => (
                      <div key={scope} className="flex items-center gap-1">
                        <input 
                          type="checkbox" 
                          checked={shortScope[scope as keyof typeof shortScope]}
                          onChange={(e) => setShortScope({...shortScope, [scope]: e.target.checked})}
                          className="w-4 h-4"
                        />
                        <label className="text-[#d1d4dc] text-xs">{scope.toUpperCase()}</label>
                      </div>
                    ))}
                  </div>

                  {/* Time Exit */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={shortTimeExit}
                      onChange={(e) => setShortTimeExit(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[80px]">Time Exit? H</label>
                    <input 
                      type="text" 
                      value={shortExitTime.h}
                      onChange={(e) => setShortExitTime({...shortExitTime, h: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                    />
                    <label className="text-[#d1d4dc]">M</label>
                    <input 
                      type="text" 
                      value={shortExitTime.m}
                      onChange={(e) => setShortExitTime({...shortExitTime, m: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                    />
                  </div>

                  {/* Fixed SL/TGT */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[60px]">Fixed SL</label>
                    <input 
                      type="text" 
                      value={shortFixedSl}
                      onChange={(e) => setShortFixedSl(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                    <label className="text-[#d1d4dc] min-w-[70px] ml-4">Fixed TGT</label>
                    <input 
                      type="text" 
                      value={shortFixedTgt}
                      onChange={(e) => setShortFixedTgt(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Smart SL */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={smartSlDisable}
                      onChange={(e) => setSmartSlDisable(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[120px]">Smart SL Disable &gt;</label>
                    <label className="text-[#d1d4dc] min-w-[30px]">Pts</label>
                    <input 
                      type="text" 
                      value={smartSlPoints}
                      onChange={(e) => setSmartSlPoints(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Trailing SL */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={shortTrailingSl}
                      onChange={(e) => setShortTrailingSl(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[100px]">Trailing SL | Act:</label>
                    <input 
                      type="text" 
                      value={shortTrailingAct}
                      onChange={(e) => setShortTrailingAct(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                    <label className="text-[#d1d4dc] min-w-[50px]">| Dist:</label>
                    <input 
                      type="text" 
                      value={shortTrailingDist}
                      onChange={(e) => setShortTrailingDist(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>
                </div>
              </div>

              {/* ========== 5. LONG STRATEGY ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 5. LONG STRATEGY ==========
                </div>
                
                <div className="space-y-4">
                  {/* Enable Long */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={enableLong}
                      onChange={(e) => setEnableLong(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[100px]">Enable Long</label>
                    <label className="text-[#d1d4dc] min-w-[40px]">Lots</label>
                    <input 
                      type="text" 
                      value={longLots}
                      onChange={(e) => setLongLots(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Long Days Selection */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[100px]">Trade Days</label>
                    {(['mon', 'tue', 'wed', 'thu', 'fri'] as const).map((day) => (
                      <label key={day} className="flex items-center gap-1 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={longDays[day]}
                          onChange={(e) => setLongDays({ ...longDays, [day]: e.target.checked })}
                          className="w-4 h-4"
                        />
                        <span className="text-[#d1d4dc] text-sm capitalize">{day}</span>
                      </label>
                    ))}
                  </div>

                  {/* Max Trades */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[140px]">Max Long Trades (0=Unl.)</label>
                    <input 
                      type="text" 
                      value={maxLongTrades}
                      onChange={(e) => setMaxLongTrades(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Long Start Time & Ignore Logic */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[100px]">Long Start Time</label>
                    <input 
                      type="text" 
                      value={longStartTime}
                      onChange={(e) => setLongStartTime(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-28"
                      placeholder="HH:MM"
                    />
                    <input 
                      type="checkbox" 
                      checked={ignoreLogicLong}
                      onChange={(e) => setIgnoreLogicLong(e.target.checked)}
                      className="w-4 h-4 ml-4"
                    />
                    <label className="text-[#d1d4dc]">Ignore logic - Consider start time</label>
                  </div>

                  {/* ADX */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[100px]">ADX</label>
                    <input 
                      type="text" 
                      value={longAdx}
                      onChange={(e) => setLongAdx(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Time Exit */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={longTimeExit}
                      onChange={(e) => setLongTimeExit(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[80px]">Time Exit? H</label>
                    <input 
                      type="text" 
                      value={longExitTime.h}
                      onChange={(e) => setLongExitTime({...longExitTime, h: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                    />
                    <label className="text-[#d1d4dc]">M</label>
                    <input 
                      type="text" 
                      value={longExitTime.m}
                      onChange={(e) => setLongExitTime({...longExitTime, m: e.target.value})}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                    />
                  </div>

                  {/* Restrict Scope */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={restrictLongScope}
                      onChange={(e) => setRestrictLongScope(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[100px]">Restrict Scope?</label>
                    
                    {['s1', 's2', 's3', 's4', 's5'].map((scope) => (
                      <div key={scope} className="flex items-center gap-1">
                        <input 
                          type="checkbox" 
                          checked={longScope[scope as keyof typeof longScope]}
                          onChange={(e) => setLongScope({...longScope, [scope]: e.target.checked})}
                          className="w-4 h-4"
                        />
                        <label className="text-[#d1d4dc] text-xs">{scope.toUpperCase()}</label>
                      </div>
                    ))}
                  </div>

                  {/* Fixed SL/TGT */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[60px]">Fixed SL</label>
                    <input 
                      type="text" 
                      value={longFixedSl}
                      onChange={(e) => setLongFixedSl(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                    <label className="text-[#d1d4dc] min-w-[70px] ml-4">Fixed TGT</label>
                    <input 
                      type="text" 
                      value={longFixedTgt}
                      onChange={(e) => setLongFixedTgt(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Trailing SL */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={longTrailingSl}
                      onChange={(e) => setLongTrailingSl(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[100px]">Trailing SL | Act:</label>
                    <input 
                      type="text" 
                      value={longTrailingAct}
                      onChange={(e) => setLongTrailingAct(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                    <label className="text-[#d1d4dc] min-w-[50px]">| Dist:</label>
                    <input 
                      type="text" 
                      value={longTrailingDist}
                      onChange={(e) => setLongTrailingDist(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>
                </div>
              </div>

              {/* ========== 6. VISUALS ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 6. VISUALS ==========
                </div>
                
                <div className="space-y-4">
                  {/* Main Table */}
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[80px]">Main Table</label>
                    <select 
                      value={mainTable} 
                      onChange={(e) => setMainTable(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
                    >
                      <option>Hide</option>
                      <option>Show</option>
                    </select>
                    
                    <label className="text-[#d1d4dc] min-w-[80px] ml-6">P&L Table</label>
                    <select 
                      value={pnlTable} 
                      onChange={(e) => setPnlTable(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
                    >
                      <option>Bottom m</option>
                      <option>Top</option>
                      <option>Hide</option>
                    </select>
                  </div>

                  {/* Regime & Indicators Checkboxes */}
                  <div className="flex items-center gap-6">
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showRegime}
                        onChange={(e) => setShowRegime(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Regime</label>
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showIndReg}
                        onChange={(e) => setShowIndReg(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Ind Reg</label>
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showTMode}
                        onChange={(e) => setShowTMode(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">T mode</label>
                    </div>

                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showTType}
                        onChange={(e) => setShowTType(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">T type</label>
                    </div>
                  </div>

                  {/* SuperTrend */}
                  <div className="flex items-center gap-3">
                    <input 
                      type="checkbox" 
                      checked={showSuperTrend}
                      onChange={(e) => setShowSuperTrend(e.target.checked)}
                      className="w-4 h-4"
                    />
                    <label className="text-[#d1d4dc] min-w-[80px]">SuperTrend</label>
                    <label className="text-[#d1d4dc] min-w-[30px]">Fac</label>
                    <input 
                      type="text" 
                      value={superTrendFactor}
                      onChange={(e) => setSuperTrendFactor(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                    <label className="text-[#d1d4dc] min-w-[30px]">Per</label>
                    <input 
                      type="text" 
                      value={superTrendPeriod}
                      onChange={(e) => setSuperTrendPeriod(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                    />
                  </div>

                  {/* Indicators */}
                  <div className="flex items-center gap-6">
                    <div className="flex items-center gap-2">
                      <input
                        type="checkbox"
                        checked={showEma20}
                        onChange={(e) => setShowEma20(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">EMA Length</label>
                      <input
                        type="number"
                        min="1"
                        value={emaPeriod}
                        onChange={(e) => setEmaPeriod(e.target.value)}
                        className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
                      />
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showVwap}
                        onChange={(e) => setShowVwap(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">VWAP</label>
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showVwma}
                        onChange={(e) => setShowVwma(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">VWMA</label>
                      <label className="text-[#d1d4dc]">Len</label>
                      <input 
                        type="text" 
                        value={vwmaLength}
                        onChange={(e) => setVwmaLength(e.target.value)}
                        className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
                      />
                    </div>
                  </div>

                  {/* Labels */}
                  <div className="flex items-center gap-6">
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showMomLabels}
                        onChange={(e) => setShowMomLabels(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Show Mom. Labels</label>
                    </div>
                    
                    <div className="flex items-center gap-2">
                      <input 
                        type="checkbox" 
                        checked={showDirLabels}
                        onChange={(e) => setShowDirLabels(e.target.checked)}
                        className="w-4 h-4"
                      />
                      <label className="text-[#d1d4dc]">Show Dir. Labels</label>
                    </div>
                  </div>
                </div>
              </div>

              {/* ========== 7. CAPITAL ========== */}
              <div>
                <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
                  ========== 7. CAPITAL ==========
                </div>
                
                <div className="space-y-4">
                  <div className="flex items-center gap-3">
                    <label className="text-[#d1d4dc] min-w-[150px]">Initial Capital (₹)</label>
                    <input 
                      type="text" 
                      value={initialCapital}
                      onChange={(e) => setInitialCapital(e.target.value)}
                      className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-32"
                    />
                  </div>

                  <div className="flex items-center gap-3 opacity-60">
                    <label className="text-[#787b86] min-w-[150px]">Max Capital Per Trade (₹)</label>
                    <input
                      type="text"
                      value={maxCapitalPerTrade}
                      disabled
                      title="Not currently used. Position sizing is controlled by Lots."
                      className="bg-[#23262f] border border-[#3a3e49] rounded px-3 py-1 text-[#787b86] w-32 cursor-not-allowed"
                    />
                  </div>

                  <div className="flex items-center gap-3 opacity-60">
                    <label className="text-[#787b86] min-w-[150px]">Risk per Trade (%)</label>
                    <input
                      type="text"
                      value={riskPercentage}
                      disabled
                      title="Not currently used. Position sizing is controlled by Lots."
                      className="bg-[#23262f] border border-[#3a3e49] rounded px-3 py-1 text-[#787b86] w-28 cursor-not-allowed"
                    />
                  </div>

                  <div className="text-[11px] text-[#787b86] italic">
                    Not currently used. Position sizing is controlled by Lots.
                  </div>
                </div>
              </div>
            </>
          )}

          {activeTab === 'style' && (
            <div className="text-gray-400">Style settings coming soon…</div>
          )}

          {activeTab === 'visibility' && (
            <div className="text-gray-400">
              Visibility settings coming soon…
            </div>
          )}

          {activeTab === 'trading' && (
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <h3 className="text-white font-semibold">⚡ Trading</h3>
              </div>
              <div className="bg-[#2a2e39] border border-[#3a3e49] rounded-lg p-4 text-sm text-[#d1d4dc]">
                <p className="mb-2 font-medium">Order placement is not available from Strategy Settings.</p>
                <p className="text-[#787b86]">
                  This window only configures strategy parameters. Place PAPER trades from the
                  dashboard Quick Trade (QTP) / Manual Trades panel, and manage strategy
                  entries/exits from the engine. No live or simulated orders are sent from here.
                </p>
              </div>
            </div>
          )}
        </div>

        {/* FOOTER */}
        <div className="flex-shrink-0 flex items-center justify-between p-4 border-t border-[#2a2e39] bg-[#1e222d] rounded-b-lg">
          <div className="flex gap-4">
            <button className="text-[#787b86] hover:text-white text-xs">Defaults</button>
          </div>
          <div className="flex gap-3">
            <button
              onClick={onClose}
              className="px-4 py-2 bg-[#2a2e39] hover:bg-[#363a45] text-white rounded transition-colors text-sm"
            >
              Cancel
            </button>
            <button
              onClick={handleSave}
              disabled={isSaving}
              className={`px-6 py-2 bg-blue-600 hover:bg-blue-700 text-white font-medium rounded transition-colors text-sm flex items-center gap-2 ${isSaving ? 'opacity-50 cursor-not-allowed' : ''}`}
            >
              {isSaving ? (
                <>
                  <div className="animate-spin rounded-full h-3 w-3 border-b-2 border-white"></div>
                  Saving...
                </>
              ) : (
                <>💾 Save Settings</>
              )}
            </button>
          </div>
        </div>
      </div>
    </>
  );
}
