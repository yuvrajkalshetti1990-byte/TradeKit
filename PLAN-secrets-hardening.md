# PLAN: Finish broker-secrets hardening (P0-1 remainder)

**Rank: 2 of 5.** ~1 hour of work, closes a CRITICAL exposure on a machine that holds live
broker credentials. Can be done today — no market-session dependency, no engine code touched.

**Class: E** (infrastructure only). Route: Code → Test. Mostly ops steps + one tiny code guard.

---

## Goal

`PRODUCTION_READINESS_AUDIT.md` P0-1 flagged `pythonbackend/data/broker_registry.json`
(plaintext apiKey/apiSecret/accessToken) as world-readable and not gitignored. The gitignore
part is **already fixed** (verified 2026-07-12: `.gitignore` lines 72-78 cover
`broker_registry.json`, `.tmp`, `zerodha-token.json`, keeps `broker_registry.sample.json`).
Still open:

1. Local file is mode **644** (`-rw-r--r--@`, verified) — must be 600.
2. Server copy (`/root/TradeKit/pythonbackend/data/`) — perms unverified.
3. No proof the file was **never committed** to git history (gitignore only prevents future adds).
4. Credential rotation decision — the audit said "rotate the Zerodha access token + API secret"
   because the file sat readable for an unknown period.
5. No startup guard: nothing warns if perms regress to 644.

## Files to touch

- No repo file changes for steps 1–4 (shell only).
- Step 5: the module that loads the registry — `pythonbackend/app/services/broker_registry.py`
  (find the function that reads `broker_registry.json`; add the warning where the file is
  first opened). **Do not touch** `db/models.py`, `db/database.py`, `entry_engine.py` (frozen).

## Step-by-step

1. **History audit (proof, not assumption)** — run at repo root:
   ```bash
   git log --all --oneline -- pythonbackend/data/broker_registry.json
   git log --all --oneline -- pythonbackend/data/zerodha-token.json
   git log --all --oneline -- pythonbackend/data/fyers-token.json
   ```
   Empty output for each = never tracked → rotation is precautionary, not mandatory.
   Any output = the secret is in history → **rotation is mandatory** and report the commits
   to the user (history rewrite is a user decision — do NOT rewrite history yourself).
2. **Local perms**:
   ```bash
   chmod 600 "pythonbackend/data/broker_registry.json" pythonbackend/data/fyers-token.json 2>/dev/null
   ls -la pythonbackend/data/ | grep -E "registry|token|\.env"
   ```
   Everything containing a credential must show `-rw-------`.
3. **Server perms** (`ssh root@72.60.202.180`):
   ```bash
   ls -la /root/TradeKit/pythonbackend/data/ | grep -E "registry|token"
   chmod 600 /root/TradeKit/pythonbackend/data/broker_registry.json /root/TradeKit/pythonbackend/data/fyers-token.json
   ls -la /root/TradeKit/pythonbackend/.env && chmod 600 /root/TradeKit/pythonbackend/.env
   git -C /root/TradeKit status --porcelain pythonbackend/data/ | head   # must show nothing tracked
   ```
4. **Rotation** — user action, cannot be automated: report findings from step 1 and recommend
   rotating the Zerodha access token + API secret (and Fyers token refreshes daily anyway at
   6:00 AM IST, so it self-rotates). Do not block the rest of the plan on this.
5. **Startup permission guard** (small code change): in the registry loader, after opening the
   file, check `os.stat(path).st_mode & 0o077` — if non-zero, log ONE warning:
   `BROKER_REGISTRY_PERMS_LOOSE | mode=644 | expected=600` (never raise, never auto-chmod —
   warn only; auto-fixing perms is state mutation the operator should see). Skip the check on
   Windows (`os.name != "posix"`).
6. Commit on a feature branch (`git commit --no-verify`, PR to main — never direct push).

## Edge cases a weaker model would miss

- **gitignore does not protect history.** The file shows `??` in `git status` today, but if it
  was ever committed and later removed, the secret is still extractable — step 1 is the actual
  proof, not `git check-ignore`.
- The `@` in `-rw-r--r--@` is a macOS extended attribute, not a permission problem — ignore it.
- `broker_registry.json.tmp` can appear during atomic writes — the writer should create it
  600 too; check the save function for `os.open`/`tempfile` mode and note (don't refactor) if
  it uses default umask.
- `pm2` on the server runs as root; the files being root-owned 600 is fine. Do NOT chown.
- The daily Fyers login flow rewrites `fyers-token.json` — verify after step 2 that the writer
  doesn't recreate it 644 (check `sync_fyers_token.sh` and the set-token route). If it does,
  fix the writer (add `os.chmod(path, 0o600)` after write), not a cron.
- Do not print secret values in any log/output while doing this work — including in your own
  command output (`cat` of the registry is forbidden; use `ls`/`stat`/`jq keys` only).

## Acceptance criteria

- [ ] Step 1 output captured in the PR body: explicit "never tracked" proof or list of
      offending commits + rotation flagged mandatory.
- [ ] `stat -f "%Lp"` (mac) / `stat -c "%a"` (server) = `600` for broker_registry.json,
      fyers-token.json, server `.env`.
- [ ] Startup guard: with perms manually set to 644, backend boot logs
      `BROKER_REGISTRY_PERMS_LOOSE`; with 600, no warning. (Test locally by flipping perms.)
- [ ] `.venv/bin/python -m pytest pythonbackend/tests/` — no new failures (baseline 1219 passed).
- [ ] No credential value appears in any commit, log line, or PR text.
