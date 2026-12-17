# AGENTS.md

## Repo state

- The repo holds the full Strata Gateway implementation, not just the plan:
  - `gateway/` — `app.py` (two listeners, owner-key auth, admin routes, hot-reload wiring),
    `config.py` (schema/validation), `ids.py` (stable public IDs), `registry.py` (discovery,
    health states, admission, expected-model guard), `proxy.py` (routing, streaming, structured
    errors, limits), `metrics.py` (per-server telemetry, admin/public views), `dashboard.py`
    (embedded admin dashboard), `reload.py` (config hot reload), `locking.py` (single instance +
    config write locks), `mock_server.py` (mock Strata servers), `__main__.py` (CLI entry).
  - `tests/` — 119 tests (config, ids, registry, metrics, proxy, reload, locking); run with
    `.venv\Scripts\python.exe -m pytest -q` (asyncio_mode=auto, ~20 s).
  - `tools/` — `capture.py` (fixture capture), `bench_reload.py` (reload stress/resource
    benchmark; `--cycles N --verbose`).
  - `fixtures/mf/`, `fixtures/ally/` — sanitized captures from the two real tailnet Strata
    servers. `docs/` — Phase 1 environment and backend-contract records plus the verified
    `installation.md` (install/configure/run/operate/troubleshoot).
- Dependencies: stdlib + aiohttp 3.x only (no LiteLLM, no database, no psutil); dev: pytest +
  pytest-asyncio. Python 3.12+ in `.venv`.
- Git: remote `origin` → `https://github.com/geronimodennis/Strata-Gateway.git` (public),
  branch `main`. Last commit `04c0d9c` (Phase 1); everything after it is uncommitted work.
  Commit signing is disabled **repo-locally** (`commit.gpgsign=false`) because the global
  gitconfig requests GPG signing but no GPG keychain is installed; keep it off or expect
  commit failures.
- `gh` CLI is authenticated as `geronimodennis` (HTTPS). If `gh auth status` fails, run
  `gh auth login --web --git-protocol https` and let the owner complete login in the browser.
- `.gitignore` excludes `gateway.json` — the real config must never be committed (per the plan).
- Work is driven by the plan document (owner directive: "please start working on this plan").
  Convention: check off plan checkboxes as items complete, and record evidence for each phase
  **Gate** plus the Phase 7 release table before advancing phases. A skipped test stays open.
  Current checkbox state is recorded inline in `Strata-Gateway-Plan.md` (Phases 1–3 partially
  complete; Phase 1 item 3, Phase 2 items 1/2/4/5/6 and Phase 3 items 1–4 are checked with
  evidence; the rest stay open with remainder notes).

## Features added on owner direction (beyond the original plan text)

- **Config hot reload** (`gateway/reload.py`): native `ReadDirectoryChangesW` watcher on
  Windows (correct `FILE_NOTIFY_INFORMATION` parsing — filename at offset 12, Action DWORD at
  offset 4; `FILE_SHARE_ALL = 0x7`), `os.stat` polling fallback, 500 ms debounce, whole-config
  validation before an atomic swap (`os.replace`), last known good retained on any failure,
  problems surfaced privately (terminal + `GET /admin/config` dashboard banner) with path/line/
  column and never on the public listener. Owner-key rotation applies live (per-request
  `hmac.compare_digest` against the live config); listener fields are flagged "Restart
  required". The gateway never writes the config file back. Verified by 14 tests plus
  `tools/bench_reload.py` (1,000 alternating valid/invalid reloads, all green).
- **Single instance** (`gateway/locking.py`): one server instance per machine via a native OS
  file lock at `%ProgramData%\Strata-Gateway\gateway.lock` (POSIX: `/tmp/strata-gateway.lock`),
  taken in `__main__.py` before config loading. No silent fallback; `LockError` on any other
  failure. Exit codes: 0 normal, 2 config error, 3 already running, 4 lock unusable.
  `ConfigWriteLock` serializes admin CLI writes per config file (`<config>.lock`), independent
  of the instance lock. Verified by 13 tests plus live CLI duplicate/crash-recovery checks.

## Plan status and external context

- The Strata checkout is cloned at `D:\Development\Strata` (revision `51c71e19b53e...`,
  `v0.2.32-19-g51c71e19b`). The verified backend contract, timing sources and live fleet
  findings are in `docs/phase1-backend-contract.md` and `docs/phase1-environment.md`. No
  engine rebuild is needed (all required measurements are natively reported).
- Command names (`strata gateway --config gateway.json`) and several API route names in the
  plan remain design targets; implemented route names differ and the deviations are recorded
  inline in the plan (admin surface at `/admin*`, public snapshot at `/public/overview`, SSE
  events route pending).
- Strata servers may ignore the requested model name; verify routing at the receiving server —
  a successful answer alone does not prove which model generated it. The gateway resolves the
  public ID (`server--model`) and forwards the backend's original model ID.
- Phase 1 remainders: per-machine Terminal build versions, remote hardware inventory, and
  unloaded-model/disconnected-client repeats against a real server.

## Hard constraints from the plan (do not violate)

- Gateway is **one asynchronous Python process** with bundled HTML/CSS/JS. No LiteLLM (service,
  library, or external registry), no database/Redis, no model weights or GPU allocation inside
  the gateway.
- Config is the local `gateway.json`; the owner key is the top-level `api_key` only — no
  environment/CLI override, no fallback key, no dashboard key management, no remote config
  writes. Key rotation: edit the file; hot reload applies it live (stop/edit/restart remains
  the conservative procedure).
- Exactly one server instance per machine, enforced by the native machine-wide lock; never add
  a fallback lock path or port-based duplicate detection.
- Two listeners: private `:8080` (admin + generation) and public read-only `:8085`. The public
  listener never accepts unlock or generation requests; public payloads exclude keys,
  addresses, raw errors, prompts, and versions.
- Reuse Strata's HTTP/auth/dashboard components where practical; the gateway runs independently
  of inference so restarts leave loaded models intact.
- Target platform is Windows (incl. a custom Radeon 780M HIP build); access control spans
  Tailscale Serve/Funnel with loopback as the default bind.