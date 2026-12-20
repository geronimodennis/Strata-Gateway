# Strata Gateway

One OpenAI-compatible endpoint for OpenCode and one dashboard for independently running
Strata servers on Windows, locally or across Tailscale. A single asynchronous Python process
sits in front of any number of Strata servers: it discovers their models, exposes stable
opaque public IDs (secret-derived tokens; internal names and paths never surface), proxies
chat completions with streaming and tool calls, and serves a single authenticated listener
by default — anonymous public monitoring, the admin dashboard and the model API on one port,
with authorization decided server-side (legacy dual-listener mode remains an explicit
`public_read_only_port` opt-in). It runs independently of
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
[`docs/installation.md`](docs/installation.md) (verified on Windows 11, Python 3.12).

## What it does

- **Discovery and health** — polls every server's `GET /v1/models` concurrently, tracks
  starting/ready/busy/unloaded/unauthorized/unreachable/incompatible states, never triggers
  generation to probe, and guards against mid-flight model swaps (`expected_model`).
- **Routing** — resolves public IDs and forwards only the model identity field; supports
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
  (health, models, overview and the read-only page at `/dashboard`) and, with server-side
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
.venv\Scripts\python.exe -m pytest -q                    # 269 tests, ~67 s
.venv\Scripts\python.exe tools\bench_reload.py           # reload stress/resource benchmark
```

Tests run against in-process mock Strata servers that mirror the captured contract
(`gateway/mock_server.py`; sanitized real-server captures in `fixtures/`).

## Documents

| Document | Contents |
| --- | --- |
| [`Strata-Gateway-Plan.md`](Strata-Gateway-Plan.md) | Implementation and release plan; checkboxes and gate evidence recorded inline. |
| [`docs/installation.md`](docs/installation.md) | Verified install/configure/run/operate/troubleshoot guide. |
| [`docs/phase1-backend-contract.md`](docs/phase1-backend-contract.md) | Verified Strata backend contract, timing sources, live fleet findings. |
| [`docs/phase1-environment.md`](docs/phase1-environment.md) | Target-machine records (hardware, revisions, tailnet nodes). |
| [`AGENTS.md`](AGENTS.md) | Repo state, conventions and hard constraints for automated work. |

## Status

All review findings (P0.1–P0.4, P1.1–P1.6, P2.1–P2.5) and the management CLI are
implemented and verified — 227 automated tests pass, including with deprecation
warnings treated as errors; see `docs/review/REVIEW-TRACKER.md` for per-item evidence.
Tailscale access control, the paired live comparison against the two real Strata
instances, long-running soak measurements and the final acceptance report remain open.