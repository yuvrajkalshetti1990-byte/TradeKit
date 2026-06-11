# Broker Adapter Contracts (BA-2)

> Status: **CONTRACT/SPEC ONLY**. No live execution. No runtime wiring.
> Phase: BA-2 (foundation). Builds on BA-1 (account registry + role routing).

This document describes the broker-neutral adapter contracts introduced in BA-2:

- `app/adapters/instruments.py` — `CanonicalInstrument`, `BrokerInstrumentRef`, enums
- `app/adapters/contracts.py` — adapter `Protocol`s + transport models
- `app/adapters/resolver.py` — FYERS resolver + Zerodha/DHAN stubs

**Nothing in BA-2 places an order, opens a socket, reconciles fills, or is imported
by any production runtime path.** PAPER trading is completely unchanged.

---

## 1. Why market data and execution are separate

A broker that gives the **best/cheapest market data** is not necessarily the broker
you want to **execute** through. The system therefore treats them as independent roles:

| Role            | Allowed brokers (BA-1 routing) |
|-----------------|--------------------------------|
| Market data     | FYERS, DHAN                    |
| Historical data | FYERS, DHAN                    |
| Strategy exec   | **ZERODHA only**               |
| QTP exec        | FYERS, DHAN, ZERODHA           |
| Manual exec     | FYERS, DHAN, ZERODHA           |

A valid future setup:

```
Market data       : FYERS
Strategy execution: ZERODHA
QTP execution     : DHAN
Manual execution  : FYERS
```

Because the same contract may carry a **different symbol per broker per role**, no
component may pass a data-provider symbol straight to an execution broker's order API.
The `CanonicalInstrument` is the single broker-neutral identity that everything maps to.

---

## 2. CanonicalInstrument

The economic identity of a contract — *what it is*, not how a broker spells it.

```python
@dataclass(frozen=True)
class CanonicalInstrument:
    exchange: str            # NSE / BSE
    underlying: str          # NIFTY / BANKNIFTY / SENSEX
    segment: str             # OPTIDX
    expiry: date
    strike: int | float
    option_type: str         # CE / PE
    lot_size: int | None
    tick_size: float | None
```

- Contains **no** FYERS/Zerodha/DHAN symbol.
- Serializable: `to_dict()` / `from_dict()` (expiry ↔ ISO string).
- `str()` → `"NIFTY 2026-06-09 23300 CE"`; `key()` → stable dict key.

Example: `NIFTY 2026-06-09 23300 CE` is one canonical object regardless of which broker
provides data or executes.

---

## 3. Symbol mapping examples (`BrokerInstrumentRef`)

One canonical instrument maps to different broker references:

| Broker  | Primary identifier(s)                         | Example field values |
|---------|-----------------------------------------------|----------------------|
| FYERS   | `data_symbol` = `execution_symbol`            | `NSE:NIFTY2660923300CE` (weekly) / `NSE:NIFTY26JUN23300CE` (monthly) |
| ZERODHA | `tradingsymbol` + `instrument_token`          | `NIFTY2660923300CE` + `12345678` *(future)* |
| DHAN    | `security_id` + `exchange_segment`            | `49081` + `NSE_FNO` *(future)* |

```python
@dataclass(frozen=True)
class BrokerInstrumentRef:
    broker: str
    canonical: CanonicalInstrument
    data_symbol: str | None
    execution_symbol: str | None
    instrument_token: str | None   # Zerodha
    security_id: str | None        # DHAN
    exchange_segment: str | None
    tradingsymbol: str | None      # Zerodha
```

FYERS symbol construction reuses the existing, already-certified pure builder
`data_engine.build_fyers_symbol()` (weekly vs monthly rules per CLAUDE.md §5). It makes
no network call.

---

## 4. Resolver behaviour

`app/adapters/resolver.py`:

- `FyersInstrumentResolver` — implemented. `to_canonical(...)` + `resolve_for_broker(...)`
  returning `data_symbol == execution_symbol` (FYERS uses one symbol for both).
- `ZerodhaInstrumentResolver`, `DhanInstrumentResolver` — `resolve_for_broker()` **raises**
  `BrokerSymbolResolutionNotImplemented` (code `BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED`).
  They never return a symbol, so a FYERS symbol can never leak into a Zerodha/DHAN order.
- `get_resolver(broker)` factory; unknown broker → `ValueError`.

---

## 5. Adapter contracts

All four are `typing.Protocol` interfaces (in `contracts.py`) — interface only, no
implementation:

- `MarketDataAdapter` — connect/disconnect/subscribe/unsubscribe/get_quote/get_quotes/health
- `HistoricalDataAdapter` — get_candles
- `ExecutionAdapter` — place_order/cancel_order/get_order_status/get_positions/get_trades
- `PositionReconciliationAdapter` — reconcile(db_positions, broker_positions, broker_orders)

Transport models: `Quote`, `Tick`, `MarketDataHealth`, `Candle`, `OrderRequest`,
`OrderResult`, `OrderStatus`, `BrokerFill`, `BrokerPosition`, `ReconciliationReport`,
`ReconciliationMismatch`.

`OrderRequest` carries the canonical instrument, the resolved `BrokerInstrumentRef`,
side, quantity, order type, product type, validity, `source` (STRATEGY/QTP/MANUAL),
`execution_account_id` (BA-1 registry id), and `client_order_id`/`correlation_id`.

> **Namespacing note:** the legacy execution-only layer (`app/adapters/models.py`,
> `interfaces.py`) already defines `OrderRequest`/`OrderResult`/`Fill` for the current
> PAPER path. The BA-2 models live in `contracts.py`'s own namespace and are kept
> separate by design — they are broker-neutral and canonical-instrument-based. BA-2 does
> not modify or replace the legacy types.

---

## 6. Strategy vs QTP/Manual execution rules

- **Strategy LIVE orders → ZERODHA only.** `strategyExecutionBroker` is fixed to ZERODHA
  in BA-1 routing and the strategy resolver path will refuse any other broker.
- **QTP / Manual LIVE orders → FYERS / DHAN / ZERODHA selectable** per BA-1 routing.
- **Market/historical data → FYERS or DHAN**, independently of the execution broker.

---

## 7. PaperExecutionAdapter compatibility (future mapping)

BA-2 does **not** modify the current `PaperExecutionAdapter`. The intended future shape:

```
Strategy / QTP / Manual
        │
        ▼
   ExecutionAdapter (contract)
        │
   ┌────┴─────────────┐
   ▼                  ▼
PaperExecutionAdapter   LiveExecutionAdapter (Zerodha/FYERS/DHAN)
(unchanged today)       (future — gated)
```

PAPER mode may later carry the selected broker account identity (BA-1
`execution_account_id`) for reporting only — **not in BA-2**, and never as a real order.

---

## 8. No LIVE orders in BA-2

- No `ExecutionAdapter` is instantiated or called.
- No `place_order`/`cancel_order` implementation exists.
- No broker order SDK is imported for execution.
- No StrategyRunner / signal / entry-exit / MTM / Book / replay / DB-trade change.

---

## 9. Future phase gates

A concrete `LiveExecutionAdapter` may only be wired once ALL of these exist
(see CLAUDE.md §13):

1. Broker authentication + account model (BA-1 ✓ for config; live tokens still pending)
2. Zerodha instruments dump → tradingsymbol/token resolution (Zerodha resolver impl)
3. `place_order()`, `get_order_status()`, `cancel_order()`
4. Positions reconciliation (`PositionReconciliationAdapter` impl) on restart
5. Order book / trade book + CE/PE actual fill storage
6. Partial-fill handling
7. Fill-based P&L

Suggested next phases:
- **BA-3** — Paper-mode role propagation (carry selected broker account identity through
  PAPER fills for reporting; still no real orders).
- **BA-4** — Read-only broker readiness per role (extend BA-1 `/routing/readiness`).
