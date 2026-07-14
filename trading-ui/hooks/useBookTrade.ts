import { useState } from "react";
import { bookTrade } from "@/services/strategy";

/**
 * useBookTrade — THE single implementation of the BOOK action (Phase 5; audit
 * finding F3: AccountSummary and PinePnLTable each implemented this handler).
 *
 * Behavior contract (identical to both originals): one booking in flight at a
 * time; ✅/❌ result strings; on success runs the caller's refresh and appends
 * the caller's extra success detail (PinePnLTable adds "· +N pts").
 */
export interface BookedTradeData {
  exit_price?: number;
  realized_pnl?: number;
  points?: number;
  [k: string]: unknown;
}

export function useBookTrade(opts: {
  /** Read at call time so the current index is always used. */
  getIndex: () => string;
  /** Refresh the caller's trade view after a successful book. */
  onBooked: () => void | Promise<void>;
  /** Optional extra text appended to the success message (e.g. " · +12 pts"). */
  successSuffix?: (d: BookedTradeData) => string;
}) {
  const { getIndex, onBooked, successSuffix } = opts;
  const [bookingId, setBookingId] = useState<string | null>(null);
  const [bookResult, setBookResult] = useState<string | null>(null);

  const book = async (tradeId: string, label: string) => {
    if (bookingId) return;
    setBookingId(tradeId);
    setBookResult(null);
    try {
      const res = await bookTrade(tradeId, getIndex());
      const data = await res.json();
      if (data.status === "success") {
        const d = data.data as BookedTradeData;
        setBookResult(
          `✅ ${label} booked @ ₹${d.exit_price} · P&L ₹${d.realized_pnl}${successSuffix ? successSuffix(d) : ""}`,
        );
        await onBooked();
      } else {
        setBookResult(`❌ ${data.detail || data.message || "Book failed"}`);
      }
    } catch {
      setBookResult("❌ Network error — backend unreachable");
    } finally {
      setBookingId(null);
    }
  };

  return { bookingId, bookResult, book };
}
