'use client';

/**
 * AiApiKeysSection — Settings ▸ AI ▸ API Keys.
 *
 * SECURITY CONTRACT (mirrors the server): this component NEVER receives a
 * stored secret. It renders only `configured`, `source` (STORE/ENV) and a
 * masked hint from GET /credentials. The input box is write-only — it holds
 * what the operator is typing right now, and is cleared the moment the save
 * round-trips. There is deliberately no "reveal" affordance: the value cannot
 * be fetched back even if the UI asked for it.
 *
 * Ollama is handled as a NON-secret: it is self-hosted and needs a base URL,
 * not an API key, so its value is shown in clear (the operator must be able to
 * confirm which host is targeted) and it is labelled accordingly.
 */

import { useCallback, useState } from 'react';
import { usePolling } from '@/hooks/usePolling';
import { getAiCredentials, putAiCredential, deleteAiCredential } from '@/services/aiIntel';
import type { AiCredentialStatus, AiCredentialsResponse } from '@/services/aiIntel';

const POLL_MS = 15000;

const PROVIDER_LABEL: Record<string, string> = {
  ANTHROPIC: 'Anthropic',
  OPENAI: 'OpenAI',
  GEMINI: 'Gemini',
  OLLAMA: 'Ollama (self-hosted)',
};

const PLACEHOLDER: Record<string, string> = {
  ANTHROPIC: 'sk-ant-…',
  OPENAI: 'sk-…',
  GEMINI: 'AIza…',
  OLLAMA: 'http://127.0.0.1:11434',
};

export default function AiApiKeysSection() {
  const [data, setData] = useState<AiCredentialsResponse['data'] | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const refresh = useCallback(async (isCancelled: () => boolean) => {
    const res = await getAiCredentials();
    if (isCancelled()) return;
    if (res) setData(res.data);
  }, []);

  usePolling(refresh, POLL_MS, { deps: [] });

  const save = async (provider: string) => {
    const value = (drafts[provider] ?? '').trim();
    if (!value) return;
    setBusy(provider); setError(null); setNotice(null);
    try {
      const res = await putAiCredential(provider, value);
      const body = await res.json().catch(() => null);
      if (res.ok) {
        // Clear the draft immediately — the secret must not linger in React
        // state or in the DOM after it has been handed to the server.
        setDrafts((d) => ({ ...d, [provider]: '' }));
        setNotice(`${PROVIDER_LABEL[provider] ?? provider} saved.`);
        await refresh(() => false);
      } else {
        setError(body?.message ?? `Failed to save ${provider}.`);
      }
    } catch {
      setError('Network error while saving.');
    } finally {
      setBusy(null);
    }
  };

  const remove = async (provider: string) => {
    setBusy(provider); setError(null); setNotice(null);
    try {
      const res = await deleteAiCredential(provider);
      const body = await res.json().catch(() => null);
      if (res.ok) {
        const st: AiCredentialStatus | undefined = body?.data;
        setNotice(
          st && st.configured && st.source === 'ENV'
            ? `Stored ${PROVIDER_LABEL[provider] ?? provider} value removed — still configured via server .env.`
            : `${PROVIDER_LABEL[provider] ?? provider} removed.`,
        );
        await refresh(() => false);
      } else {
        setError(body?.message ?? `Failed to remove ${provider}.`);
      }
    } catch {
      setError('Network error while removing.');
    } finally {
      setBusy(null);
    }
  };

  const providers = data?.providers ?? [];
  const selected = data?.selectedProvider;
  const selectedOk = data?.selectedProviderConfigured;

  return (
    <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
      <div className="flex items-center justify-between">
        <div className="text-gray-200 text-sm font-medium">API Keys</div>
        {data && (
          <span
            className="text-[11px] px-2 py-0.5 rounded border"
            style={selectedOk
              ? { color: 'var(--bull)', borderColor: 'var(--bull)' }
              : { color: 'var(--bear)', borderColor: 'var(--bear)' }}
          >
            {selectedOk ? `${selected} READY` : `${selected} NOT CONFIGURED`}
          </span>
        )}
      </div>

      {/* The single most important line here: if the SELECTED provider has no
          credential, the engine still runs but publishes rules-only. Say so. */}
      {data && !selectedOk && (
        <div className="text-[11px] px-2 py-1.5 rounded"
             style={{ color: 'var(--bear)', background: 'color-mix(in oklch, var(--bear) 12%, var(--bg-2))' }}>
          <strong>{selected}</strong> is the selected provider but has no credential configured.
          Predictions will still publish, but <strong>rules-only</strong> (degraded) — the LLM
          review layer is skipped entirely.
        </div>
      )}

      <p className="text-[11px]" style={{ color: 'var(--text-lo)' }}>
        Keys are stored on the server (owner-readable only) and are never sent back to this
        browser — only a masked hint is shown. Saving takes effect immediately; no restart.
      </p>

      {error && <div className="text-[11px]" style={{ color: 'var(--bear)' }}>{error}</div>}
      {notice && <div className="text-[11px]" style={{ color: 'var(--bull)' }}>{notice}</div>}

      {providers.map((p) => {
        const isOllama = p.provider === 'OLLAMA';
        return (
          <div key={p.provider} className="border-t border-gray-800 pt-3 space-y-1.5">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-sm text-gray-200 w-44">{PROVIDER_LABEL[p.provider] ?? p.provider}</span>
              {p.configured ? (
                <span className="text-[11px]" style={{ color: 'var(--bull)' }}>
                  ● configured{p.source === 'ENV' ? ' (from server .env)' : ''}
                </span>
              ) : (
                <span className="text-[11px]" style={{ color: 'var(--text-lo)' }}>○ not configured</span>
              )}
              {p.masked && (
                <code className="text-[11px] px-1.5 py-0.5 rounded bg-[#0f172a] text-gray-400">
                  {p.masked}
                </code>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <input
                // Ollama's base URL is not a secret; everything else is.
                type={isOllama ? 'text' : 'password'}
                autoComplete="off"
                spellCheck={false}
                value={drafts[p.provider] ?? ''}
                placeholder={p.configured
                  ? (isOllama ? PLACEHOLDER[p.provider] : 'enter a new value to replace')
                  : (PLACEHOLDER[p.provider] ?? '')}
                onChange={(e) => setDrafts((d) => ({ ...d, [p.provider]: e.target.value }))}
                className="bg-[#0f172a] border border-gray-700 rounded px-2 py-1 text-sm text-gray-200 w-72"
              />
              <button
                onClick={() => save(p.provider)}
                disabled={busy === p.provider || !(drafts[p.provider] ?? '').trim()}
                className="btn-save disabled:opacity-40"
              >
                {busy === p.provider ? '…' : p.configured ? 'Update' : 'Add'}
              </button>
              <button
                onClick={() => remove(p.provider)}
                disabled={busy === p.provider || !p.configured}
                title={p.source === 'ENV'
                  ? 'Removes the stored value only — a value in the server .env cannot be unset from the UI.'
                  : undefined}
                className="btn-reset disabled:opacity-40"
              >
                Remove
              </button>
            </div>
          </div>
        );
      })}
    </div>
  );
}
