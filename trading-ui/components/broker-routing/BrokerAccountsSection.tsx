'use client'

import React from 'react';
import {
  ALL_BROKERS, DATA_BROKERS, inputCls, ROLE_LABELS, selectCls,
  tokenBadge, type Account, type AccountForm, type Broker, type Roles,
} from './shared';

/**
 * Phase F decomposition — the "Accounts" responsibility (Broker Accounts list
 * + add/edit form). Pure presentational for the list; the in-progress edit
 * `form` state is lifted from the parent (its raw setState function is passed
 * down as `setForm`, same pattern as the rest of this decomposition) so field
 * edits stay a single, non-duplicated source of truth. All backend-touching
 * mutations (save/validate/delete/login) are callbacks owned by the parent.
 */

const setFormRole = (
  form: AccountForm,
  setForm: React.Dispatch<React.SetStateAction<AccountForm | null>>,
  key: keyof Roles,
  val: boolean,
) => setForm((prev) => (prev ? { ...prev, roles: { ...prev.roles, [key]: val } } : prev));

// Allowed brokers for the form's role selection depend on which roles are on.
function formBrokerOptions(form: AccountForm | null): Broker[] {
  if (!form) return ALL_BROKERS;
  if (form.roles.strategyExecution) return ['ZERODHA'];
  if (form.roles.marketData || form.roles.historicalData) return DATA_BROKERS;
  return ALL_BROKERS;
}

interface Props {
  accounts: Account[];
  form: AccountForm | null;
  setForm: React.Dispatch<React.SetStateAction<AccountForm | null>>;
  accountMsg: string | null;
  validatingId: string | null;
  loginLoadingId: string | null;
  exchangingId: string | null;
  onStartNew: () => void;
  onStartEdit: (a: Account) => void;
  onSaveAccount: () => void;
  onValidateAccount: (id: string) => void;
  onDeleteAccount: (id: string) => void;
  onLoginZerodha: (id: string) => void;
}

export default function BrokerAccountsSection({
  accounts, form, setForm, accountMsg,
  validatingId, loginLoadingId, exchangingId,
  onStartNew, onStartEdit, onSaveAccount, onValidateAccount, onDeleteAccount, onLoginZerodha,
}: Props) {
  return (
    <section className="space-y-4">
      <div className="flex items-center justify-between">
        <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">5. Broker Accounts</h4>
        <button
          onClick={onStartNew}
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
                    onClick={() => onLoginZerodha(a.id)}
                    disabled={loginLoadingId === a.id || exchangingId === a.id}
                    className="px-3 py-1 bg-green-700 hover:bg-green-600 disabled:opacity-50 text-white rounded text-xs"
                    title="Open Zerodha Kite login. After login, the token is auto-linked to this account."
                  >
                    {loginLoadingId === a.id ? 'Opening…' : exchangingId === a.id ? 'Linking…' : 'Login / Token'}
                  </button>
                  <button
                    onClick={() => onValidateAccount(a.id)}
                    disabled={validatingId === a.id}
                    className="px-3 py-1 bg-indigo-700 hover:bg-indigo-600 disabled:opacity-50 text-white rounded text-xs"
                    title="Read-only Zerodha profile/token check. Does not enable LIVE."
                  >
                    {validatingId === a.id ? 'Validating…' : 'Validate'}
                  </button>
                </>
              )}
              <button
                onClick={() => onStartEdit(a)}
                className="px-3 py-1 bg-gray-700 hover:bg-gray-600 text-white rounded text-xs"
              >
                Edit
              </button>
              <button
                onClick={() => onDeleteAccount(a.id)}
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
                {formBrokerOptions(form).map((b) => (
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
                    onChange={(e) => setFormRole(form, setForm, r.key, e.target.checked)}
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
              onClick={onSaveAccount}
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
  );
}
