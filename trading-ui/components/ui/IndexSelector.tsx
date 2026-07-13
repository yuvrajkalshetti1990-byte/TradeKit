'use client'

import React from "react";

/**
 * IndexSelector — the single index picker (Phase 5; audit finding F3: two
 * hardcoded ['NIFTY','SENSEX','BANKNIFTY'] button rows lived in page.tsx).
 * First component in the shared UI layer (UI_ARCHITECTURE §9).
 */
const INDEXES = ["NIFTY", "SENSEX", "BANKNIFTY"] as const;

export function IndexSelector({
  value,
  onChange,
}: {
  value: string;
  onChange: (index: string) => void;
}) {
  return (
    <div className="seg-dark">
      {INDEXES.map((index) => (
        <button
          key={index}
          onClick={() => onChange(index)}
          className="px-3 py-1 text-sm font-medium rounded-md transition-colors"
          style={value === index
            ? { background: "var(--accent)", color: "#fff" }
            : { color: "var(--text-mid)" }}
        >
          {index}
        </button>
      ))}
    </div>
  );
}
