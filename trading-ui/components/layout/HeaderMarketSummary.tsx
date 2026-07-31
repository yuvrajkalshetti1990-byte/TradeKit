'use client'

import React from 'react';
import { useAuth } from '@/providers/AuthProvider';
import { useIndexQuotes, useMarketSession } from '@/providers/MarketProvider';
import { useStrategyStatus } from '@/providers/StrategyProvider';

/**
 * HeaderMarketSummary — the single chip row in the navbar.
 *
 * Every chip answers exactly ONE question. Before this, the same facts were
 * smeared across three places and two of them could disagree:
 *   - market phase lived in the NIFTY suffix ("pre-open" / "(closed)") AND in the
 *     engine badge ("● ON · MARKET CLOSED"), sourced from `session.sessionState`
 *     and `strategyStatus.marketOpen` respectively — two sources for one fact;
 *   - POST_CLOSE, HOLIDAY and the two pre-open sub-phases all collapsed to
 *     "(closed)", which is wrong on a holiday and after 15:30.
 *
 * Now:
 *   NIFTY / BANK / VIX  → price (+ staleness date when the quote is not fresh)
 *   SESSION             → market phase, the ONLY consumer of sessionState
 *   MODE                → PAPER vs LIVE
 *   ENGINE              → engine state, composed with broker validity
 *   FYERS / ZERODHA     → per-broker token validity
 *
 * All data comes from providers that are already polled (auth, market, strategy).
 * Ref-counted singletons: this adds subscribers, not requests.
 */

/* ---------------------------------------------------------------- primitives */

type Tone = 'neutral' | 'good' | 'warn' | 'bad' | 'muted';

const TONE: Record<Tone, string> = {
  neutral: 'bg-gray-800/60 border-gray-700 text-gray-300',
  good: 'bg-green-600/15 border-green-600/40 text-green-400',
  warn: 'bg-amber-600/15 border-amber-600/40 text-amber-400',
  bad: 'bg-red-600/20 border-red-500/50 text-red-400',
  muted: 'bg-gray-800/40 border-gray-700/60 text-gray-500',
};

function Chip({
  tone = 'neutral', title, className = '', pulse = false, children,
}: {
  tone?: Tone; title?: string; className?: string; pulse?: boolean;
  children: React.ReactNode;
}) {
  return (
    <span
      title={title}
      className={`flex items-center gap-1 shrink-0 whitespace-nowrap rounded-full border px-2.5 py-1
        text-[11px] font-medium leading-none ${TONE[tone]} ${pulse ? 'animate-pulse' : ''} ${className}`}
    >
      {children}
    </span>
  );
}

/** Full label ≥xl, abbreviation below — the "abbreviate before hiding" step. */
function Label({ full, short }: { full: string; short: string }) {
  return (
    <>
      <span className="hidden xl:inline text-gray-500">{full}</span>
      <span className="xl:hidden text-gray-500">{short}</span>
    </>
  );
}

const mono = 'font-mono font-semibold';

/* ------------------------------------------------------------------- session */

/** Backend states (pythonbackend/app/models/market_session.py `_time_state`). */
const SESSION_UI: Record<string, { label: string; tone: Tone; dot: string; title: string }> = {
  CLOSED:              { label: 'CLOSED',   tone: 'muted', dot: '◐', title: 'Market closed — before 09:00 IST' },
  PRE_OPEN_COLLECTION: { label: 'PRE-OPEN', tone: 'warn',  dot: '◑', title: 'Pre-open collection window (09:00–09:08 IST). Orders collected, no matching yet.' },
  PRE_OPEN_REFERENCE:  { label: 'PRE-REF',  tone: 'warn',  dot: '◕', title: 'Pre-open reference window (09:08–09:15 IST). Reference price forming.' },
  NORMAL_OPEN:         { label: 'OPEN',     tone: 'good',  dot: '●', title: 'Normal session (09:15–15:30 IST). The only phase where entries are possible.' },
  POST_CLOSE:          { label: 'POST',     tone: 'muted', dot: '◒', title: 'Post-close — after 15:30 IST' },
  HOLIDAY:             { label: 'HOLIDAY',  tone: 'muted', dot: '✕', title: 'Exchange holiday — no session today' },
};

/* ------------------------------------------------------------------ component */

export default function HeaderMarketSummary() {
  const {
    connected, fyersConnected, zerodhaConnected, zerodhaLoginSessionValid,
    loaded: authLoaded,
  } = useAuth();
  const quotes = useIndexQuotes() as Record<string, {
    ltp?: number | null; fresh?: boolean; changePercent?: number | null; quoteTime?: string | null;
  } | undefined> | null;
  const session = useMarketSession();
  const strategyStatus = useStrategyStatus() as {
    engineRunning?: boolean; isWarmingUp?: boolean;
    invariant_breach?: boolean; executionMode?: string;
    config?: { timeframe_minutes?: number };
  } | null;

  const nifty = quotes?.nifty ?? null;
  const bank = quotes?.bankNifty ?? null;
  const vix = quotes?.vix ?? null;
  const timeframe = strategyStatus?.config?.timeframe_minutes?.toString() ?? '3';
  const isLive = strategyStatus?.executionMode === 'LIVE';

  // Quote staleness is a PRICE fact, not a session fact — a stale quote shows the
  // date it came from. The market phase is the session chip's job and is no longer
  // duplicated here as "(closed)" / "pre-open".
  const staleDate = (q: typeof nifty) =>
    q?.ltp != null && q.fresh !== true && q.quoteTime
      ? new Date(q.quoteTime.slice(0, 10) + 'T00:00:00')
          .toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
      : null;

  const niftyStale = staleDate(nifty);
  const niftyChange = nifty?.ltp != null && nifty.fresh === true ? (nifty.changePercent ?? null) : null;

  const sess = SESSION_UI[session?.sessionState ?? ''] ?? null;

  return (
    <>
      {/* ---- prices ---------------------------------------------------------- */}

      {/* NIFTY — never hidden at any width. */}
      <Chip title={niftyStale ? `Last traded ${niftyStale} — quote is not fresh` : 'NIFTY 50 spot'}>
        <Label full="NIFTY" short="NF" />
        {nifty?.ltp != null ? (
          <>
            <span className={`${mono} text-gray-100`}>{nifty.ltp.toLocaleString('en-IN')}</span>
            {niftyStale ? (
              <span className="text-gray-500">({niftyStale})</span>
            ) : niftyChange !== null ? (
              <span className={niftyChange >= 0 ? 'text-green-400' : 'text-red-400'}>
                {niftyChange >= 0 ? '+' : ''}{niftyChange}%
              </span>
            ) : null}
          </>
        ) : <span className="text-gray-600">--</span>}
      </Chip>

      {/* BANKNIFTY — hidden below lg. */}
      <Chip className="hidden lg:flex" title="BANK NIFTY spot">
        <Label full="BANK" short="BN" />
        {bank?.ltp != null ? (
          <>
            <span className={`${mono} text-blue-400 hidden xl:inline`}>{bank.ltp.toLocaleString('en-IN')}</span>
            <span className={`${mono} text-blue-400 xl:hidden`}>{(bank.ltp / 1000).toFixed(1)}K</span>
          </>
        ) : <span className="text-gray-600">--</span>}
      </Chip>

      {/* VIX — hidden below xl. */}
      <Chip className="hidden xl:flex" title="India VIX">
        <span className="text-gray-500">VIX</span>
        {vix?.ltp != null
          ? <span className={`${mono} text-amber-400`}>{vix.ltp.toFixed(2)}</span>
          : <span className="text-gray-600">--</span>}
      </Chip>

      {/* ---- state ----------------------------------------------------------- */}

      {/* Date — hidden below xl. */}
      <Chip className="hidden xl:flex" tone="muted">
        {new Date().toLocaleDateString('en-GB', { day: '2-digit', month: 'short' })}
      </Chip>

      {/* SESSION — market phase. Never hidden: it decides whether anything can
          trade at all. Falls back to nothing when the backend omits/UNKNOWNs the
          block, rather than inventing a phase from the wall clock. */}
      {sess && (
        <Chip tone={sess.tone} title={sess.title}>
          <span>{sess.dot}</span>
          <span>{sess.label}</span>
        </Chip>
      )}

      {/* MODE — never hidden. LIVE is red because it is the loudest fact here. */}
      <Chip
        tone={isLive ? 'bad' : 'neutral'}
        title={isLive
          ? 'LIVE routing authority — signals place real broker orders when readiness is met'
          : 'PAPER — simulation against live market data. No real broker orders.'}
      >
        {isLive ? 'LIVE' : 'PAPER'}
      </Chip>

      {/* ENGINE — never hidden. Composed from engineRunning + invariant_breach +
          broker validity. The ⚠ NO BROKER state is the one that must never be
          missed: a running engine on an expired token looks healthy from the
          engine's own flag alone (tokens expire daily at 06:00 IST). */}
      <EngineChip
        status={strategyStatus}
        brokerOk={connected}
        authLoaded={authLoaded}
      />

      {/* ---- brokers --------------------------------------------------------- */}
      {/* Name visible ≥lg; below that they collapse to a coloured dot with the
          same tooltip, so the fact survives even on a phone.

          The two are NOT rendered from one shared rule, because the backend flags
          are not symmetric (see services/broker.ts). Fyers is token presence —
          binary. Zerodha is `liveReady`, a full capability evaluation, so it has a
          third state: logged in, but the protected trading endpoints are not
          authorized (LIVE-17 — profile can return 200 while orders/trades/positions
          return 403). Painting that red with "log in again" would send you to fix
          the wrong thing. */}
      <BrokerChip
        name="Fyers"
        state={!authLoaded ? 'loading' : fyersConnected ? 'ok' : 'down'}
        okTitle="Fyers — access token present."
        downTitle="Fyers — no access token. Tokens expire daily at 06:00 IST; log in again."
      />
      <BrokerChip
        name="Zerodha"
        state={
          !authLoaded ? 'loading'
            : zerodhaConnected ? 'ok'
            : zerodhaLoginSessionValid ? 'partial'
            : 'down'
        }
        okTitle="Zerodha — login and protected trading endpoints both authorized (liveReady)."
        partialTitle="Zerodha — LOGGED IN, but trading is not authorized: the protected endpoints (orders / trades / positions) are not reachable. Re-logging in will NOT fix this — check API permissions. See Settings → Broker Routing."
        downTitle="Zerodha — not connected. No valid login session."
      />

      {/* TF — read-only; changing it restarts the engine, so it lives in Strategy
          Settings. First to drop because it is the least urgent and is reachable
          in one click. */}
      <Chip
        className="hidden 2xl:flex"
        tone="muted"
        title="Engine timeframe. Change it in Strategy Settings → Inputs — it restarts the engine."
      >
        TF {timeframe}m
      </Chip>
    </>
  );
}

/* ---------------------------------------------------------------- sub-chips */

function EngineChip({ status, brokerOk, authLoaded }: {
  status: { engineRunning?: boolean; isWarmingUp?: boolean; invariant_breach?: boolean; executionMode?: string } | null;
  brokerOk: boolean;
  authLoaded: boolean;
}) {
  if (status === null) {
    return <Chip tone="muted" title="Loading engine status">◌</Chip>;
  }

  if (status.invariant_breach) {
    return (
      <Chip tone="bad" pulse title="Engine HALTED — invariant breach. This is NOT a user-initiated stop.">
        ● HALTED
      </Chip>
    );
  }

  if (status.engineRunning) {
    // Composite danger state: running, but no broker token. The engine's own flag
    // says "ON" and looks healthy — only combining the two facts reveals that it
    // cannot fetch quotes or place orders.
    if (authLoaded && !brokerOk) {
      return (
        <Chip tone="warn" pulse title="Engine is RUNNING but no broker token is valid — it cannot fetch quotes or place orders. Log in again.">
          ⚠ ON · NO BROKER
        </Chip>
      );
    }
    if (status.isWarmingUp) {
      return <Chip tone="warn" pulse title="Engine is gathering data bars">⏳ WARMING</Chip>;
    }
    return <Chip tone="good" title="Engine running">● ON</Chip>;
  }

  // Stopped. Muted red + square glyph, never pulsing — an intentional stop must
  // not read like the HALTED breach above.
  return (
    <Chip
      tone="neutral"
      className="!text-red-400/70 !border-red-800/40 !bg-red-900/15"
      title="Engine is stopped (user-initiated). Start it from the ON/OFF toggle in the dashboard rail."
    >
      ■ OFF
    </Chip>
  );
}

type BrokerState = 'loading' | 'ok' | 'partial' | 'down';

/**
 * `partial` = connected enough to log in, not enough to trade. Only Zerodha can
 * reach it today, but the state is modelled generically rather than special-cased
 * so a future broker with the same split does not need a second component.
 * A broker that never reports it simply never passes it.
 */
function BrokerChip({
  name, state, okTitle, partialTitle, downTitle,
}: {
  name: string;
  state: BrokerState;
  okTitle: string;
  partialTitle?: string;
  downTitle: string;
}) {
  const view: Record<BrokerState, { tone: Tone; dot: string; title: string; pulse?: boolean }> = {
    loading: { tone: 'muted', dot: '◌', title: `${name} — checking…` },
    ok:      { tone: 'good',  dot: '●', title: okTitle },
    partial: { tone: 'warn',  dot: '◐', title: partialTitle ?? okTitle },
    down:    { tone: 'bad',   dot: '●', title: downTitle },
  };
  const v = view[state];
  return (
    <Chip tone={v.tone} title={v.title}>
      <span>{v.dot}</span>
      <span className="hidden lg:inline">{name}</span>
      {/* Half-filled dot alone is easy to miss at 11px, so the partial state also
          carries a glyph that reads as "attention" without a colour dependency. */}
      {state === 'partial' && <span className="hidden lg:inline">⚠</span>}
    </Chip>
  );
}
