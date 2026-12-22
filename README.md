<p align="center">
  <img src="https://raw.githubusercontent.com/geronimodennis/Strata-Gateway/main/assets/strata-gateway-logo.svg" alt="Strata Gateway" width="96">
</p>

# Strata Gateway

Strata Gateway unifies any number of independently running Strata servers into a single
OpenAI-compatible endpoint — one URL for OpenCode and every other client, one dashboard for
the whole fleet. A single asynchronous Python process sits in front of your servers on
Windows, Linux and macOS, locally or across Tailscale: it discovers their models and
publishes them through one stable catalog — readable public IDs by default
(`model-server-token`; the opaque secret-derived `m_` tokens remain valid routing keys) —
proxies chat completions with streaming and tool calls to whichever server serves the model,
and serves the admin dashboard, monitoring and the model API on one authenticated listener
by default (legacy dual-listener mode remains an explicit `public_read_only_port` opt-in).
It runs independently of
inference — restarting or upgrading the gateway never touches loaded models.

Dependencies: Python 3.12+ standard library and `aiohttp` only. No LiteLLM, no database,
no Redis, no GPU stack inside the gateway.

## Quick start

```powershell
git clone https://github.com/geronimodennis/Strata-Gateway.git
cd Strata-Gateway
python -m venv .venv
.venv\Scripts\activate
pip install .

# first run: no gateway.json -> interactive setup (listeners, owner key,
# optional first server), then the gateway starts in the same invocation
python -m gateway

# or start against an existing configuration
strata-gateway --config gateway.json
```

Management commands (no server started, no instance lock):

```powershell
python -m gateway --status                 # config + running-instance status
python -m gateway --list-models            # registered models (also --verbose, --json)
python -m gateway --models                 # interactive model menu
python -m gateway --add-model              # register a model (wizard)
python -m gateway --edit-model             # alias / enabled / monitoring (wizard)
python -m gateway --remove-model           # exclude a model (persisted)
```

Full instructions — configuration fields, secrets, single-instance behaviour and exit
codes, access model, hot reload, key rotation, verification and troubleshooting — are in
[`docs/installation.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/docs/installation.md) (verified on Windows 11, Python 3.12; the
test suite runs on Windows, Linux and macOS in CI).

## How to run

The gateway is one foreground process. `strata-gateway` (the console script created by
`pip install .`) and `python -m gateway` are the same program:

```powershell
# run with the project's gateway.json (the default location)
strata-gateway
strata-gateway --config C:\path\to\gateway.json

# noisier logging while diagnosing
strata-gateway --config gateway.json --log-level DEBUG

# check config + running-instance status without starting anything
strata-gateway --status
```

- **Configuration.** `gateway.json` holds the listener, the owner key and the server list
  (see `gateway.json.example`; every field is documented in the installation guide).
  Without it, the first run opens an interactive setup; the gateway never writes the
  config back itself. Defaults bind loopback `127.0.0.1:8080`.
- **One instance per machine.** A second start exits `3` naming the live instance. Exit
  codes: `0` normal, `2` config error, `3` already running, `4` lock unusable.
- **Stop and restart.** Ctrl+C stops cleanly and the OS releases the lock; Strata servers
  keep their loaded models, so restarting the gateway never touches inference.
- **Hot reload.** Edit `gateway.json` and save: the owner key, server set, per-model
  policy and `pageTitle` apply live; invalid edits keep the last known good config;
  listener fields are flagged *Restart required*.
- **Public monitoring** is OFF by default — enable it with the owner-only **Allow public
  monitoring** switch in the dashboard (gateway-wide, persisted in `gateway.state.json`
  beside the config; the owner's `gateway.json` is never written).
- **Client access.** Point OpenCode at an `openai-compatible` provider with base URL
  `http://127.0.0.1:8080/v1` and the owner key as the API key. The catalog advertises
  readable model IDs; both ID forms (readable and opaque `m_` token) route to the same
  model. Model IDs are routing identifiers, never credentials — inference always needs
  the owner key.

## What it does

- **Discovery and health** — polls every server's `GET /v1/models` concurrently, tracks
  starting/ready/busy/unloaded/unauthorized/unreachable/incompatible states, never triggers
  generation to probe, and guards against mid-flight model swaps (`expected_model`).
- **Readable catalog** — advertises human-readable model IDs `{model}-{server}-{token}`
  by default (the opaque `m_` tokens remain valid keys resolving to the same route), with
  native model names labelled `"model (worker)"` and verified capabilities — modalities,
  vision, tool/reasoning support and reasoning-effort levels from each worker's OWN
  report; unknown stays unknown, never inferred.
- **Routing** — resolves readable and opaque public IDs (and pinned aliases) to the same
  route and forwards only the model identity field; supports
  JSON and incremental SSE (keep-alives, tool-call fragments, single `[DONE]`), with
  structured errors (400/401/404/409/429/502/503/504), bounded pools/bodies/streams and
  separate connect/first-token/idle timeouts. Client disconnects cancel backend work.
- **Config hot reload** — watches `gateway.json` natively (debounced, validated, atomic
  swap); the owner key, server set and intervals apply live; invalid edits keep the last
  known good config and report problems privately with path/line/column. Listener changes
  are flagged *Restart required*.
- **Single instance** — one server per machine enforced by a native OS lock; the OS
  releases it on crash. Exit codes: `0` normal, `2` config error, `3` already running,
  `4` lock unusable.
- **One listener by default** — the same port serves anonymous public monitoring
  (health, models, overview and the read-only page at `/dashboard`) gated by the owner's
  **Allow public monitoring** toggle (default OFF), and, with server-side
  authentication, the owner surface (generation, admin dashboard at `/admin` with
  per-server drill-down); public payloads carry no keys, addresses, raw errors, prompts or
  versions. The legacy dual-listener shape (private `:8080` + public read-only `:8085`)
  remains an explicit `public_read_only_port` opt-in.
- **Management CLI** — `--status`, `--models`, `--list-models`, `--add-model`,
  `--edit-model`, `--remove-model`: interactive wizards over the config file with
  discovery, manual offline entries, aliases, conflict detection and atomic saves
  that preserve BOM and permissions. Runs without starting listeners or taking the
  instance lock; lazy startup keeps the aiohttp stack out of management processes.

## Development

```powershell
.venv\Scripts\python.exe -m pytest -q                    # 447 tests, ~80 s
.venv\Scripts\python.exe tools\bench_reload.py           # reload stress/resource benchmark
```

Tests run against in-process mock Strata servers that mirror the captured contract
(`gateway/mock_server.py`; sanitized real-server captures in `fixtures/`).

## Documents

| Document | Contents |
| --- | --- |
| [`Strata-Gateway-Plan.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/Strata-Gateway-Plan.md) | Implementation and release plan; checkboxes and gate evidence recorded inline. |
| [`docs/installation.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/docs/installation.md) | Verified install/configure/run/operate/troubleshoot guide. |
| [`docs/phase1-backend-contract.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/docs/phase1-backend-contract.md) | Verified Strata backend contract, timing sources, live fleet findings. |
| [`docs/phase1-environment.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/docs/phase1-environment.md) | Target-machine records (hardware, revisions, tailnet nodes). |
| [`AGENTS.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/AGENTS.md) | Repo state, conventions and hard constraints for automated work. |

## Status

The review items and the owner-directed features (readable public IDs, public monitoring
toggle, native model names, verified capabilities) are implemented and verified — **447
automated tests pass**, including with deprecation warnings treated as errors; see
`docs/review/REVIEW-TRACKER.md` for per-item evidence. Remaining open work: the OpenCode
picker round trip (P1.15), the WebUI Models tab (P1.14), receiving-worker trace proof under
the new IDs (P1.13), Tailscale access control, the paired live comparison against the real
Strata instances, long-running soak measurements and the final acceptance report.
