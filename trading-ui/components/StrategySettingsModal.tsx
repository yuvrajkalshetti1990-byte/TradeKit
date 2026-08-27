'use client';

import React, { useEffect, useRef, useState } from 'react';
import {
  getStrategyConfigRaw, saveStrategyConfig,
} from '@/services/strategy';
import SetupIndexTimeSection, { type ExpiryDateValue } from './strategy-settings/SetupIndexTimeSection';
import TimeframeControl from './strategy-settings/TimeframeControl';
import StrikeSelectionSection, { type StrikeRow } from './strategy-settings/StrikeSelectionSection';
import AutoStrikePreviewSection from './strategy-settings/AutoStrikePreviewSection';
import LogicSettingsSection, { type VwapScope } from './strategy-settings/LogicSettingsSection';
import ShortStrategySection, {
  type DaysMap, type ExitTimeValue, type ScopeMap,
} from './strategy-settings/ShortStrategySection';
import LongStrategySection from './strategy-settings/LongStrategySection';
import VisualsSection from './strategy-settings/VisualsSection';
import CapitalSection from './strategy-settings/CapitalSection';
import TradingTabContent from './strategy-settings/TradingTabContent';

interface StrategySettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
  defaultTab?: 'inputs' | 'style' | 'visibility' | 'trading';
}

/**
 * Phase F decomposition (frontend audit — behavior-preserving only).
 *
 * This modal remains the SOLE owner of all form state, fetchConfig, and
 * handleSave — the sections below (components/strategy-settings/*) are pure
 * presentational children receiving values + the parent's own setState
 * functions as props. The one exception is AutoStrikePreviewSection, which
 * owns its own private preview-only state (documented there) because that
 * state never appears in the save payload — moving it was demonstrably safe
 * and cut its prop surface from ~24 values to 4.
 *
 * "style" and "visibility" tabs are 1-line placeholders in current main — no
 * decomposition needed/applicable (kept inline).
 */
/** Per-strike override input → payload value.
 *  '' (or whitespace, or unparseable) → null = inherit the leg value.
 *  '0' → 0, a real override (for max trades, 0 means UNLIMITED).
 *  Blank and 0 are deliberately NOT collapsed together. */
function strikeOverride(raw: string | undefined): number | null {
  const t = (raw ?? '').trim();
  if (t === '') return null;
  const n = parseInt(t, 10);
  return Number.isNaN(n) ? null : n;
}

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
  const [expiryDate, setExpiryDate] = useState<ExpiryDateValue>({ dd: '13', mm: '01', yy: '26' });
  const [startDate, setStartDate] = useState({ dd: '30', mm: '12', yy: '2025' });
  const [endDate, setEndDate] = useState({ dd: '31', mm: '12', yy: '2099' });

  // Strike Selection
  const [strikes, setStrikes] = useState<StrikeRow[]>([
    { id: 1, enabled: false, chart: false, index: true, price: '25700' },
    { id: 2, enabled: true, chart: false, index: true, price: '25800' },
    { id: 3, enabled: true, chart: false, index: true, price: '25850', atm: true },
    { id: 4, enabled: true, chart: true, index: true, price: '25900' },
    { id: 5, enabled: false, chart: false, index: true, price: '26100' },
  ]);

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
  const [vwapScope, setVwapScope] = useState<VwapScope>({
    s1: false, s2: false, s3: false, s4: false, s5: false
  });

  // Short Strategy
  const [enableShort, setEnableShort] = useState(true);
  const [shortLots, setShortLots] = useState('2');
  const [shortDays, setShortDays] = useState<DaysMap>({
    mon: true, tue: true, wed: true, thu: true, fri: true
  });
  const [maxShortTrades, setMaxShortTrades] = useState('0');
  const [shortStartTime, setShortStartTime] = useState('14:00');
  const [ignoreLogicShort, setIgnoreLogicShort] = useState(false);
  // Opening Trade Mode — instrument of the ignore-logic opening entry only.
  const [openingTradeModeShort, setOpeningTradeModeShort] = useState<'BOTH' | 'CE_ONLY' | 'PE_ONLY'>('BOTH');
  const [restrictShortScope, setRestrictShortScope] = useState(true);
  const [shortScope, setShortScope] = useState<ScopeMap>({
    s1: false, s2: true, s3: true, s4: true, s5: false
  });
  const [shortTimeExit, setShortTimeExit] = useState(true);
  const [shortExitTime, setShortExitTime] = useState<ExitTimeValue>({ h: '14', m: '30' });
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
  const [longDays, setLongDays] = useState<DaysMap>({
    mon: true, tue: true, wed: true, thu: true, fri: true
  });
  const [maxLongTrades, setMaxLongTrades] = useState('1');
  const [longStartTime, setLongStartTime] = useState('09:15');
  const [ignoreLogicLong, setIgnoreLogicLong] = useState(true);
  const [openingTradeModeLong, setOpeningTradeModeLong] = useState<'BOTH' | 'CE_ONLY' | 'PE_ONLY'>('BOTH');
  const [longAdx, setLongAdx] = useState('20');
  const [longTimeExit, setLongTimeExit] = useState(true);

  // Reset tab when modal opens
  useEffect(() => {
    if (isOpen) {
      setActiveTab(defaultTab);
      fetchConfig();
    }
  }, [isOpen, defaultTab, indexSelection]);

  const fetchConfig = async () => {
    try {
      const response = await getStrategyConfigRaw(indexSelection);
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
            atm: idx === 2,
            // null/undefined → '' (inherit). A real 0 must render as "0", not blank,
            // so compare against null rather than using `|| ''`.
            shortLots: s.shortLots == null ? '' : String(s.shortLots),
            longLots: s.longLots == null ? '' : String(s.longLots),
            shortMaxTrades: s.shortMaxTrades == null ? '' : String(s.shortMaxTrades),
            longMaxTrades: s.longMaxTrades == null ? '' : String(s.longMaxTrades),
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
          setOpeningTradeModeShort(config.short.openingTradeMode ?? 'BOTH');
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
          setOpeningTradeModeLong(config.long.openingTradeMode ?? 'BOTH');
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

        // Strategy kill switch (only maxConsecutiveLosses is editable here — the
        // route allowlists that single field inside config.risk).
        if (config.risk?.maxConsecutiveLosses != null) {
          setMaxConsecutiveLosses(String(config.risk.maxConsecutiveLosses));
        }
      }
    } catch (err) {
      console.error('Error fetching config:', err);
    }
  };

  const [longExitTime, setLongExitTime] = useState<ExitTimeValue>({ h: '15', m: '10' });
  const [restrictLongScope, setRestrictLongScope] = useState(true);
  const [longScope, setLongScope] = useState<ScopeMap>({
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

  // Strategy kill switches (config.risk.*). Distinct from the LIVE risk store
  // (/api/v1/live/risk-config), which owns dailyMtmLimit / maxLotsPerOrder.
  const [maxConsecutiveLosses, setMaxConsecutiveLosses] = useState('5');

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
      // These four override keys MUST be sent on every save. PUT /config replaces
      // the strikes list wholesale (_deep_merge replaces lists), so omitting them
      // would silently wipe every per-strike override on any settings save.
      // '' → null (inherit); '0' → 0, which for max trades legitimately means
      // unlimited, so never collapse 0 into null.
      strikes: strikes.map(s => ({
        label: `S${s.id}`,
        enabled: s.enabled,
        chart: s.chart,
        show_index: s.index,
        price: parseFloat(s.price) || 0,
        shortLots: strikeOverride(s.shortLots),
        longLots: strikeOverride(s.longLots),
        shortMaxTrades: strikeOverride(s.shortMaxTrades),
        longMaxTrades: strikeOverride(s.longMaxTrades),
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
        openingTradeMode: openingTradeModeShort,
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
        openingTradeMode: openingTradeModeLong,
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
      riskPercentage: parseFloat(riskPercentage) || 2,
      // The route allowlists exactly this one field inside config.risk; anything
      // else sent here would be ignored, so nothing else is sent.
      risk: {
        maxConsecutiveLosses: Math.max(1, parseInt(maxConsecutiveLosses) || 5),
      }
    };

    try {
      const response = await saveStrategyConfig({ config });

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
              {/* Engine timeframe — moved out of the dashboard header (round 2).
                  Destructive: changing it restarts the engine. */}
              <TimeframeControl />

              <SetupIndexTimeSection
                indexSelection={indexSelection}
                setIndexSelection={setIndexSelection}
                expiryDate={expiryDate}
                setExpiryDate={setExpiryDate}
              />

              <StrikeSelectionSection strikes={strikes} setStrikes={setStrikes} />

              <AutoStrikePreviewSection
                indexSelection={indexSelection}
                isOpen={isOpen}
                setStrikes={setStrikes}
                setExpiryDate={setExpiryDate}
              />

              <LogicSettingsSection
                calcMode={calcMode} setCalcMode={setCalcMode}
                filterChop={filterChop} setFilterChop={setFilterChop}
                chopValue={chopValue} setChopValue={setChopValue}
                breakdownWindow={breakdownWindow} setBreakdownWindow={setBreakdownWindow}
                useMomentum={useMomentum} setUseMomentum={setUseMomentum}
                useTrend={useTrend} setUseTrend={setUseTrend}
                useVwapRev={useVwapRev} setUseVwapRev={setUseVwapRev}
                minRevSize={minRevSize} setMinRevSize={setMinRevSize}
                restrictVwapScope={restrictVwapScope} setRestrictVwapScope={setRestrictVwapScope}
                vwapScope={vwapScope} setVwapScope={setVwapScope}
              />

              <ShortStrategySection
                strikes={strikes} setStrikes={setStrikes}
                enableShort={enableShort} setEnableShort={setEnableShort}
                shortLots={shortLots} setShortLots={setShortLots}
                shortDays={shortDays} setShortDays={setShortDays}
                maxShortTrades={maxShortTrades} setMaxShortTrades={setMaxShortTrades}
                shortStartTime={shortStartTime} setShortStartTime={setShortStartTime}
                ignoreLogicShort={ignoreLogicShort} setIgnoreLogicShort={setIgnoreLogicShort}
                openingTradeModeShort={openingTradeModeShort} setOpeningTradeModeShort={setOpeningTradeModeShort}
                restrictShortScope={restrictShortScope} setRestrictShortScope={setRestrictShortScope}
                shortScope={shortScope} setShortScope={setShortScope}
                shortTimeExit={shortTimeExit} setShortTimeExit={setShortTimeExit}
                shortExitTime={shortExitTime} setShortExitTime={setShortExitTime}
                shortFixedSl={shortFixedSl} setShortFixedSl={setShortFixedSl}
                shortFixedTgt={shortFixedTgt} setShortFixedTgt={setShortFixedTgt}
                smartSlDisable={smartSlDisable} setSmartSlDisable={setSmartSlDisable}
                smartSlPoints={smartSlPoints} setSmartSlPoints={setSmartSlPoints}
                shortTrailingSl={shortTrailingSl} setShortTrailingSl={setShortTrailingSl}
                shortTrailingAct={shortTrailingAct} setShortTrailingAct={setShortTrailingAct}
                shortTrailingDist={shortTrailingDist} setShortTrailingDist={setShortTrailingDist}
              />

              <LongStrategySection
                strikes={strikes} setStrikes={setStrikes}
                enableLong={enableLong} setEnableLong={setEnableLong}
                longLots={longLots} setLongLots={setLongLots}
                longDays={longDays} setLongDays={setLongDays}
                maxLongTrades={maxLongTrades} setMaxLongTrades={setMaxLongTrades}
                longStartTime={longStartTime} setLongStartTime={setLongStartTime}
                ignoreLogicLong={ignoreLogicLong} setIgnoreLogicLong={setIgnoreLogicLong}
                openingTradeModeLong={openingTradeModeLong} setOpeningTradeModeLong={setOpeningTradeModeLong}
                longAdx={longAdx} setLongAdx={setLongAdx}
                longTimeExit={longTimeExit} setLongTimeExit={setLongTimeExit}
                longExitTime={longExitTime} setLongExitTime={setLongExitTime}
                restrictLongScope={restrictLongScope} setRestrictLongScope={setRestrictLongScope}
                longScope={longScope} setLongScope={setLongScope}
                longFixedSl={longFixedSl} setLongFixedSl={setLongFixedSl}
                longFixedTgt={longFixedTgt} setLongFixedTgt={setLongFixedTgt}
                longTrailingSl={longTrailingSl} setLongTrailingSl={setLongTrailingSl}
                longTrailingAct={longTrailingAct} setLongTrailingAct={setLongTrailingAct}
                longTrailingDist={longTrailingDist} setLongTrailingDist={setLongTrailingDist}
              />

              <VisualsSection
                mainTable={mainTable} setMainTable={setMainTable}
                pnlTable={pnlTable} setPnlTable={setPnlTable}
                showRegime={showRegime} setShowRegime={setShowRegime}
                showIndReg={showIndReg} setShowIndReg={setShowIndReg}
                showTMode={showTMode} setShowTMode={setShowTMode}
                showTType={showTType} setShowTType={setShowTType}
                showSuperTrend={showSuperTrend} setShowSuperTrend={setShowSuperTrend}
                superTrendFactor={superTrendFactor} setSuperTrendFactor={setSuperTrendFactor}
                superTrendPeriod={superTrendPeriod} setSuperTrendPeriod={setSuperTrendPeriod}
                showEma20={showEma20} setShowEma20={setShowEma20}
                emaPeriod={emaPeriod} setEmaPeriod={setEmaPeriod}
                showVwap={showVwap} setShowVwap={setShowVwap}
                showVwma={showVwma} setShowVwma={setShowVwma}
                vwmaLength={vwmaLength} setVwmaLength={setVwmaLength}
                showMomLabels={showMomLabels} setShowMomLabels={setShowMomLabels}
                showDirLabels={showDirLabels} setShowDirLabels={setShowDirLabels}
              />

              <CapitalSection
                initialCapital={initialCapital} setInitialCapital={setInitialCapital}
                maxCapitalPerTrade={maxCapitalPerTrade}
                riskPercentage={riskPercentage}
              />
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
            <TradingTabContent
              maxConsecutiveLosses={maxConsecutiveLosses}
              setMaxConsecutiveLosses={setMaxConsecutiveLosses}
            />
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
