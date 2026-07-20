'use client'

import React from 'react';
import { Shield } from 'lucide-react';

/**
 * Phase F decomposition (AccountSummary — header account selector). Pure
 * presentational; read-only broker accounts list + selection stay owned by
 * the parent (accounts/accountsLoaded/activeAccountId come from a GET
 * /api/v1/broker/accounts effect that stays in AccountSummary). This bar
 * never creates, edits, or stores broker accounts, and holds no secrets.
 */
export interface BrokerAccount {
  id: string;
  broker: string;
  accountName: string;
  clientId?: string;
  enabled?: boolean;
  tokenStatus?: string;
  lastValidatedAt?: string | null;
}

interface Props {
  accounts: BrokerAccount[];
  accountsLoaded: boolean;
  activeAccountId: string;
  onSelectAccount: (id: string) => void;
}

export default function AccountSelectorBar({
  accounts, accountsLoaded, activeAccountId, onSelectAccount,
}: Props) {
  // NOTE: the original inline JSX had an extra closing </div> after the two
  // dropdown+button rows, so the "Account List (when multiple)" chip strip
  // renders OUTSIDE the bg-[#1f2937] header div — as a sibling, not nested
  // inside it. That is a pre-existing structural quirk with zero behavior
  // change requested by this program; reproduced exactly via the Fragment
  // below rather than "fixed" as part of a mechanical extraction.
  return (
    <>
      <div className="bg-[#1f2937] border-b border-gray-700 px-3 py-2">
        <div className="flex items-center justify-between gap-2 flex-wrap mb-2">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs text-gray-400">Account:</span>
            {accountsLoaded && accounts.length === 0 ? (
              <span className="text-xs text-gray-400 italic">
                No broker accounts configured · Add account in Broker Routing
              </span>
            ) : (
              <select
                value={activeAccountId}
                onChange={(e) => onSelectAccount(e.target.value)}
                disabled={accounts.length === 0}
                className="bg-gray-700 border border-gray-600 rounded px-2 py-1 text-xs text-white focus:outline-none focus:border-blue-400 disabled:opacity-50"
              >
                {accounts.map(acc => (
                  <option key={acc.id} value={acc.id}>
                    {acc.accountName} ({acc.broker})
                  </option>
                ))}
              </select>
            )}
            <span className="text-[10px] text-gray-500 border border-gray-700 rounded px-1.5 py-0.5">
              Execution: PAPER
            </span>
          </div>

          <div className="flex gap-2">
            <button
              disabled={true}
              className="px-3 py-1.5 rounded-md text-xs font-bold bg-gray-700/50 text-gray-500 border border-gray-600/30 cursor-not-allowed flex items-center gap-2"
              title="Real broker order execution is not yet implemented in the current shadow-validation phase."
            >
              <Shield size={12} />
              Live Execution Pending
            </button>
            <button
              disabled
              title="Add accounts from Settings > Broker Routing"
              className="bg-green-600/40 text-green-300/50 px-3 py-1.5 rounded-md text-xs font-bold flex items-center gap-1 cursor-not-allowed opacity-50"
            >
              <span className="text-lg">+</span> Add Account
            </button>
            <button
              disabled
              title="Manage/remove accounts from Settings > Broker Routing"
              className="bg-red-600/40 text-red-300/50 px-3 py-1.5 rounded-md text-xs font-bold cursor-not-allowed opacity-50"
            >
              Remove
            </button>
          </div>
        </div>
      </div>

      {/* Account List (when multiple) — read-only broker accounts */}
      {accounts.length > 1 && (
        <div className="mt-2 flex flex-wrap gap-1">
          {accounts.map(acc => (
            <div
              key={acc.id}
              onClick={() => onSelectAccount(acc.id)}
              className={`px-2 py-1 rounded text-[10px] cursor-pointer transition-colors ${
                acc.id === activeAccountId
                  ? 'bg-blue-600 text-white'
                  : 'bg-gray-700 text-gray-300 hover:bg-gray-600'
              }`}
            >
              {acc.accountName}
              <span className="ml-1 text-gray-400">{acc.broker}</span>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
