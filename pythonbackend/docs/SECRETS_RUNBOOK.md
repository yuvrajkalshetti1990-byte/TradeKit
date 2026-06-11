# Secrets Runbook

> Created: Phase 1A (Production-Readiness Remediation, 2026-06-11).
> Scope: local credential files only. No broker calls, no runtime logic.

## Credential files (NEVER commit any of these)

| File | Contents | Gitignored | Required mode |
|---|---|---|---|
| `pythonbackend/data/broker_registry.json` | Plaintext broker `apiKey`, `apiSecret`, `accessToken` (Zerodha + Fyers) | YES (Phase 1A) | `600` |
| `pythonbackend/data/broker_registry.json.tmp` | Atomic-write temp copy of the above | YES (Phase 1A) | n/a (transient) |
| `pythonbackend/data/zerodha-token.json` | Zerodha access token (module-level legacy path, `zerodha_model.py`) | YES (Phase 1A) | `600` |
| `pythonbackend/data/fyers-token.json` | Fyers daily access token | YES (pre-existing) | `600` |
| `pythonbackend/.env` | Broker keys, `FIA_TOKEN`, env overrides | YES (pre-existing) | `600` |

`pythonbackend/data/broker_registry.sample.json` is the only tracked registry file.
It is a secret-free template — it must never contain a real key, secret, or token.

## chmod 600 requirement

After creating or restoring any credential file:

```bash
chmod 600 pythonbackend/data/broker_registry.json
chmod 600 pythonbackend/data/fyers-token.json
chmod 600 pythonbackend/.env
# if present:
chmod 600 pythonbackend/data/zerodha-token.json
```

Note: `broker_registry.py:_save()` rewrites the file via a `.json.tmp` replace. If the
mode reverts to 644 after a registry save, re-apply `chmod 600`. (A umask/permission-
preserving fix in `_save()` is out of Phase 1A scope — runtime logic untouched.)

## MANDATORY: rotate exposed Zerodha credentials

The Zerodha `apiSecret` and `accessToken` in `broker_registry.json` were stored
plaintext with mode 644 and the file was un-gitignored for some period (audit P0-1).
Treat them as exposed:

1. Log in to the Kite developer console and regenerate the API secret for the app.
2. Invalidate the current session (logout) so the existing access token dies.
3. Re-login through the registry token flow to store a fresh access token.
4. `chmod 600 pythonbackend/data/broker_registry.json` afterwards.

Rotation is **manual and operator-performed** — tooling must never rotate broker
credentials automatically. This rotation is a checklist item before any first real
order (audit §19).

## New machine / fresh clone setup

1. `cp pythonbackend/data/broker_registry.sample.json pythonbackend/data/broker_registry.json`
2. Fill accounts via the Broker Registry API/UI (it persists to the same file).
3. `chmod 600 pythonbackend/data/broker_registry.json`
4. The backend tolerates a missing registry file (`broker_registry.py:_load()` returns
   an empty default) — the copy step is convenience, not a hard requirement.
