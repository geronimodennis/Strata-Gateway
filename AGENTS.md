# AGENTS.md

## Repo state

- The repo holds the full Strata Gateway implementation, not just the plan:
  - `gateway/` — `app.py` (single-port listener by default with server-side auth — P1.7 —
    plus legacy dual-listener mode, owner-key auth, admin routes, hot-reload wiring),
    `config.py` (schema/validation), `ids.py` (stable public IDs + readable model IDs),
    `registry.py` (discovery, health states, admission, expected-model guard, aliases,
    native model objects + verified capability evidence), `proxy.py` (routing, streaming,
    structured errors, limits), `metrics.py` (per-server telemetry, admin/public views),
    `dashboard.py` (embedded private dashboard with per-server drill-down + unified public
    Monitor page gated by the owner's monitoring toggle), `state.py` (gateway-wide runtime
    preferences — the `allow_public_monitoring` toggle in `gateway.state.json`),
    `redact.py` (server-aware infrastructure isolation), `ingress.py` (trusted-ingress +
    transport rules), `worker_settings.py` (per-worker settings targeting), `reload.py`
    (config hot reload), `locking.py` (single instance + config write locks), `cli.py`
    (management CLI: status/listing/add/edit/remove wizards, setup wizard, atomic
    persistence), `mock_server.py` (mock Strata servers), `__main__.py` (CLI entry with
    lazy startup).
  - `tests/` — 447 tests (auth, cli, config, dashboard, dialects, ids, isolation, locking,
    metrics, parity-tool, public-monitoring, proxy, redaction, registry, reload,
    worker-settings); run with
    `.venv\Scripts\python.exe -m pytest -q`
    (asyncio_mode=auto, ~80 s). The suite is also green with `-W error::DeprecationWarning`
    and runs on Windows, Linux and macOS in CI.
  - `tools/` — `capture.py` (fixture capture), `bench_reload.py` (reload stress/resource
    benchmark; `--cycles N --verbose`), `parity.py` (P1.19 direct-versus-gateway live
    acceptance harness; `--server NAME`, `--skip`, `--op-timeout`, `--out`).
  - `fixtures/mf/`, `fixtures/ally/` — sanitized captures from the two real tailnet Strata
    servers. `docs/` — Phase 1 environment and backend-contract records plus the verified
    `installation.md` (install/configure/run/operate/troubleshoot).
- Dependencies: stdlib + aiohttp 3.x only (no LiteLLM, no database, no psutil); dev: pytest +
  pytest-asyncio. Python 3.12+ in `.venv`.
- Git: remote `origin` → `https://github.com/geronimodennis/Strata-Gateway.git` (public),
  branch `main`. Last commit `eed0358` — the 0.2.0 release batch: version 0.2.0 with the
  unified endpoint description and Windows/Linux/macOS classifiers, README/docs/AGENTS
  platform updates, CI test matrix (ubuntu/macos/windows) with `skip-existing` publish,
  and the reload burst-test convergence fix; tag `v0.2.0` + GitHub release + PyPI trusted
  publish follow. The prior batch `85cc76e` (21–22 December) carried the public monitoring
  toggle, native model names, verified capabilities and readable public model IDs with
  opaque `m_` IDs kept as valid routing keys (owner decision, 21 December 2026 —
  supersedes P0.6's opaque-only advertisement). 447 tests green; working tree clean. The active
  working checklist is
  `docs/review/REVIEW-TRACKER.md` (baseline `390228c`, 17 December 2026) — keep it updated
  and treat it as the source of truth for review status.
  Commit signing is disabled **repo-locally** (`commit.gpgsign=false`) because the global
  gitconfig requests GPG signing but no GPG keychain is installed; keep it off or expect
  commit failures.
- `gh` CLI is authenticated as `geronimodennis` (HTTPS). If `gh auth status` fails, run
  `gh auth login --web --git-protocol https` and let the owner complete login in the browser.
- `.gitignore` excludes `gateway.json` — the real config must never be committed (per the plan).
- Work is driven by the plan document (owner directive: "please start working on this plan").
  Convention: check off plan checkboxes as items complete, and record evidence for each phase
  **Gate** plus the Phase 7 release table before advancing phases. A skipped test stays open.
  Current checkbox state is recorded inline in `Strata-Gateway-Plan.md`; the review tracker
  (`docs/review/REVIEW-TRACKER.md`) carries every review item to DONE with evidence. Remaining
  open work: Phase 1 remainders, Phase 4 paired live comparison, Phase 5 Tailscale setup,
  Phase 6 soak measurements and the final acceptance report against the two real instances.

## GitHub and PyPI release procedure

When the owner authorizes a GitHub release, include PyPI publication and
verification in the same task. A published GitHub Release triggers
`.github/workflows/pypi.yml` automatically, including prereleases. Pushing a
tag alone does not publish. Manual workflow runs test and build only.

1. Review the diff, release blockers and current GitHub/PyPI versions. Choose
   an unused version, update `pyproject.toml`, retain `readme = "README.md"`
   and verify README installation commands, badges, logo and absolute links.
   Preserve unrelated work. Never reuse a published version or move a release tag.
2. Run the full suite with `-W error::DeprecationWarning`. Build in a fresh
   directory with `python -m build --outdir <dir>`, run
   `python -m twine check --strict <dir>/*` and
   `python tools/check_release.py --dist <dir>`. Review both distributions.
3. Push the approved commit and matching `vX.Y.Z` tag, then publish the
   GitHub Release with release notes using `gh release create vX.Y.Z
   --verify-tag --title "Strata Gateway vX.Y.Z" --notes-file <notes>`.
   Use the owner's authenticated GitHub CLI. Events created by a workflow's
   default `GITHUB_TOKEN` generally do not trigger another workflow.
4. Find the `release` event for that tag with `gh run list --workflow pypi.yml
   --event release --branch vX.Y.Z` and follow `gh run watch <id> --exit-status`.
   Confirm all three OS tests, strict package checks, trusted publishing and
   post-publish verification. Inspect the rendered PyPI description and links.
5. Record the commit, tag, Actions and package URLs, exact checks and outcomes
   in `docs/review/REVIEW-TRACKER.md` and `docs/phase7-release.md`. Report any
   unverified checks. If verification alone fails, retry only that job after
   diagnosing it. Check PyPI before retrying a failed upload; never bypass
   Trusted Publishing or issue a replacement release without authorization.

## Features added on owner direction (beyond the original plan text)

- **Config hot reload** (`gateway/reload.py`): native `ReadDirectoryChangesW` watcher on
  Windows (correct `FILE_NOTIFY_INFORMATION` parsing — filename at offset 12, Action DWORD at
  offset 4; `FILE_SHARE_ALL = 0x7`); the `os.stat` polling fallback (1 s interval) is the
  supported watcher on Linux/macOS. 500 ms debounce, whole-config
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
- **Management CLI + first-run setup** (`gateway/cli.py`, `gateway/__main__.py`):
  `--status`, `--models`, `--list-models`, `--add-model`, `--edit-model`, `--remove-model`
  with numbered wizards, discovery, manual offline entries, aliases, shared-server warnings,
  removal defaults to No with persisted exclusions, and listing in normal/verbose/clean-JSON
  forms online and offline. Saves serialize under `ConfigWriteLock`, detect external changes,
  validate the complete candidate and replace atomically preserving BOM and permissions
  (Windows read-only targets are handled). Missing config opens setup interactively; unattended
  runs exit 2 naming the interactive command; a confirmed duplicate exits 3 before any setup;
  after setup saves, normal startup continues in the same invocation. Lazy startup: management,
  help and duplicate paths import no aiohttp and no `gateway.app` (measured: `--help` ~155 ms
  vs full app import ~535 ms). Verified by 54 tests (`tests/test_cli.py`).
- **Dashboard drill-down + public page** (`gateway/dashboard.py`): the private dashboard keeps
  a server selector and opens a per-server detail pane (generation progress, context/models,
  speeds/cache, drafts, last request row, bounded history; missing metrics and stale telemetry
  marked explicitly; reconnects by polling). P1.5 follow-up: polling renders silently —
  build-once/patch-in-place DOM updates preserve identity, focus, selection, scroll, disclosure
  state, the active tab and per-worker drafts; native Strata formatting (en-dash missing
  values, full-width five-column layout, complete Model portlet). P1.5 browser-defect fixes
  (19 December): SVG-safe class attribute updates (no `className` assignment on SVG elements),
  raw-byte VRAM/RAM converted to binary GB with the total inline, per-component failure
  isolation under `guard()` (one throw marks its own card and never suppresses siblings),
  and classified poll failures (network / HTTP status / session expired / invalid JSON /
  invalid payload). Live Chrome acceptance passed: zero console errors over 60+ polls.
  The public page at
  `GET /dashboard` (and `GET /`) renders the SAME Monitor components in public mode (no second
  public page — P1.7 follow-up), fed by the sanitized `/public/overview` snapshot only; in
  single-port mode the same endpoint is adaptive — anonymous clients get the public page,
  authenticated clients the admin dashboard. One shared upstream sample feeds both views.
  Anonymous monitoring is gated by the owner's **Allow public monitoring** toggle (default
  OFF; see the toggle bullet below). Verified by `tests/test_dashboard.py` (20 tests, incl.
  the silent-update regression harness and the browser-defect regressions) plus the
  metrics/auth/public-monitoring suites.
- **Single-port access** (P1.7, owner direction; `gateway/app.py`): by default one listener
  serves public monitoring and (server-side authenticated) admin + inference. Authorization is
  enforced server-side on every route: anonymous clients get only sanitized public monitoring
  (rate-limited per client IP) and ONLY while the owner has enabled the monitoring toggle
  (default OFF — `/health`, discovery, inference and sign-in stay independent); the owner
  bearer key unlocks the full surface; a browser unlock exchanges the key for an HttpOnly
  session that unlocks monitoring but not inference; logout returns to public monitoring.
  Invalid explicit credentials are never silently downgraded;
  the gateway is agnostic to the network in place (owner directive 20 December 2026,
  trust-the-network — supersedes the 19 December tailnet-range rule): it accepts the
  protocol that actually arrives and does not gate credentials on transport, so any remote
  peer (loopback, LAN, tailnet, public) may unlock and present a bearer over plain HTTP;
  protecting the wire is the deployment's responsibility and no specific technology
  (Serve/Funnel, a VPN, a reverse proxy) is required. The session cookie's Secure flag and
  the proxy's image-file URL scheme still mirror the real transport; trusted ingress stays
  loopback-only for bucketing/origin. Private responses are `Cache-Control: no-store`. An
  explicit `public_read_only_port` keeps
  the legacy dual-listener deployment unchanged (the same toggle gates its public listener).
  Verified by `tests/test_auth.py` (single-port suite, incl. the transport-policy tests)
  plus `tests/test_config.py` and `tests/test_cli.py`.
- **Public monitoring toggle + runtime state** (P1.7 follow-up, owner decision 21 December
  2026; `gateway/state.py`, `gateway/app.py`, `gateway/dashboard.py`): a gateway-wide
  **Allow public monitoring** switch in the private dashboard — enabling it grants everyone
  read-only access, gateway-wide. ONE `RuntimeState` instance per process is shared by every
  listener and browser session, loaded once at startup (missing/invalid/corrupted/unreadable
  fails CLOSED to disabled), persisted in `gateway.state.json` beside the active config (the
  owner's `gateway.json` is never written; git-ignored), atomic replacement from a
  same-directory temporary preserving permissions, enable-persists-FIRST and
  disable-revokes-immediately. `GET/POST /admin/state` (Origin-validated, strict boolean,
  effective value + saved flag + warning, never a path/traceback) is the only write path;
  sign-out never changes the toggle. When OFF, `/`, `/dashboard`, `/public/overview` and
  `/gateway/public/metrics` answer a disabled notice (browsers) or 401
  `public_monitoring_disabled` (API clients). Verified by `tests/test_public_monitoring.py`
  (12 tests) plus live probe on the running gateway.
- **Readable public model IDs + native model names** (owner decision 21 December 2026;
  `gateway/ids.py`, `gateway/registry.py`, P1.13 revision): the catalog advertises
  human-readable model IDs `{model-name}-{server-display-name}-{computed-id}` (e.g.
  `qwen4-iq3-xxs-strata-zf13-xqopmnvnutux4cyw`) by default; the opaque `m_` IDs remain
  valid routing keys — both forms resolve to the SAME published route by the FULL identifier
  (readable parts are never parsed or trusted), one catalog entry per route. Components are
  normalized (lowercase, hyphenated, bounded 64/32, unsafe characters dropped) from the
  sanitized native model name (then safe native id, then approved config label) and the
  approved server display name; the computed suffix is the FULL secret-derived token (P0.6
  secret file), never truncated, computed once per publication — stable across republish,
  restart and key rotation. `public_label` returns the approved `display_name` or the native
  model's own name, appended with the server display name as `"label (worker)"`; the catalog
  entry IS the sanitized native model object with the gateway-required overrides only.
  Native Strata is the source of truth for model metadata; an infrastructure-bearing label
  never becomes a public label. IDs are routing identifiers, never credentials. Verified by
  `tests/test_ids.py` (+4), `tests/test_registry.py` (+4) and `tests/test_dialects.py` (+1),
  plus live verification on all three workers.
- **Native model-serving parity** (P1.17–P1.19, 18–19 December; `gateway/registry.py`,
  `gateway/proxy.py`, `tools/parity.py`): the catalog publishes client-neutral models with
  stable public IDs and verified capabilities — input/output modalities, vision and image
  generation from each worker's OWN report; tool/reasoning support from the worker's own
  `/props` evidence matched to the loaded model (`supports_tool_calls`, an explicit
  generation flag or a verified conditional thinking template). `supports_preserve_reasoning`
  describes history rendering only. The reasoning-effort vocabulary comes from the model's
  own chat template and the selected level from its `/settings` (distinct from support);
  config declarations fill only what native evidence leaves unknown (an explicit native
  false precedes a config true); unknown stays null and is never inferred. The catalog entry
  IS the sanitized native model object with the gateway-required overrides only. Explicit
  route handlers for every native
  dialect: Chat Completions, Messages, Responses (plain + stream), token counting, model
  detail, conditional image generation with URL rewrite and file retrieval
  (`GET /v1/images/files/{name}`), and the `/v1/v1/*` aliases; dialect-specific terminal
  markers (chat `data: [DONE]`, messages `message_stop`, responses `response.completed`/
  `.incomplete`/`.failed`); modelless requests answer 400 `missing_model` (never an arbitrary
  worker); identity fails closed on every generation (P0.5). `tools/parity.py` runs the live
  direct-versus-gateway acceptance (in-process gateway from the config, read-only, ephemeral
  port, hard per-operation deadline): final strata-ally run 110 checks, 0 failed, 8 recorded
  (documented error-code/conditional-field divergences). Conditional
  native fields (`reasoning_content`, thinking/reasoning items, `timings`, `strata_*`) are
  recorded, not failed — the native builders add them only when the model produced them.
  Verified by `tests/test_dialects.py` (36) and `tests/test_parity_tool.py` (11).

## Plan status and external context

- The Strata checkout is cloned at `D:\Development\Strata` (revision `51c71e19b53e...`,
  `v0.2.32-19-g51c71e19b`). The verified backend contract, timing sources and live fleet
  findings are in `docs/phase1-backend-contract.md` and `docs/phase1-environment.md`. No
  engine rebuild is needed (all required measurements are natively reported).
- Command names (`strata gateway --config gateway.json`) and several API route names in the
  plan remain design targets; implemented route names differ and the deviations are recorded
  inline in the plan (admin surface at `/admin*`, public snapshot at `/public/overview`,
  public read-only page at `/dashboard`, SSE events route pending).
- Strata servers may ignore the requested model name; verify routing at the receiving server —
  a successful answer alone does not prove which model generated it. The gateway resolves the
  public ID (a readable `{model}-{server}-{token}` ID by default, or the opaque `m_` token —
  both over the dedicated secret file; P0.6 + owner decision 21 December 2026; stable across
  restarts and key rotation) and forwards the backend's original model ID.
- Phase 1 remainders: per-machine Terminal build versions, remote hardware inventory, and
  unloaded-model/disconnected-client repeats against a real server.

## Hard constraints from the plan (do not violate)

- Gateway is **one asynchronous Python process** with bundled HTML/CSS/JS. No LiteLLM (service,
  library, or external registry), no database/Redis, no model weights or GPU allocation inside
  the gateway.
- Config is the local `gateway.json`; the owner key is the top-level `api_key` only — no
  environment/CLI override, no fallback key, no dashboard key management, no remote config
  writes. Gateway-managed runtime preferences (the public monitoring toggle) live in the
  separate `gateway.state.json` beside the config — the gateway never writes `gateway.json`.
  Key rotation: edit the file; hot reload applies it live (stop/edit/restart remains
  the conservative procedure).
- Presentation: `pageTitle` (optional, top level) sets the browser-tab title and page header
  of every page; omitted → `Strata Gateway` (`config.DEFAULT_PAGE_TITLE`). Non-empty string,
  stored stripped; the setup wizard asks for it. Read per request from the live config, so it
  hot-reloads with the atomic swap (no reloader change).
- Exactly one server instance per machine, enforced by the native machine-wide lock; never add
  a fallback lock path or port-based duplicate detection.
- Listeners: **single-port mode is the default** (owner direction, review item P1.7 — this
  supersedes the plan's two-listener mandate for new configurations). One listener serves
  public monitoring and, with server-side authentication, admin + inference. An explicit
  `public_read_only_port` opts in to the legacy dual-listener deployment (private `:8080` +
  public read-only `:8085`), which keeps its existing behaviour exactly: the legacy public
  listener never accepts unlock or generation requests; public payloads exclude keys,
  addresses, raw errors, prompts, and versions in both modes. The public overview also
  publishes the configured server display name for presentation (owner directive,
  19 December 2026). Server routing labels stay opaque `s_` tokens; model routing accepts
  the readable public IDs advertised by default AND the opaque `m_` tokens as valid keys
  (P0.6 + owner decision 21 December 2026). Anonymous public monitoring is gated by the
  owner's gateway-wide toggle, persisted in `gateway.state.json` and failing closed.
- Reuse Strata's HTTP/auth/dashboard components where practical; the gateway runs independently
  of inference so restarts leave loaded models intact.
- Target platforms are **Windows, Linux and macOS** (owner expansion, 22 December 2026 — not
  Windows-only). Windows remains the primary fleet target (incl. a custom Radeon 780M HIP
  build); access control spans Tailscale Serve/Funnel with loopback as the default bind.
  Platform-specific behaviour: the single-instance lock is `%ProgramData%\Strata-Gateway\
  gateway.lock` on Windows and `/tmp/strata-gateway.lock` on POSIX (fcntl.flock); config
  watching is event-driven (`ReadDirectoryChangesW`) on Windows and an `os.stat` polling
  fallback (1 s) on Linux/macOS. CI runs the full suite on ubuntu, macOS and Windows.
