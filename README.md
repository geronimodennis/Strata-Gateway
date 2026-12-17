# Strata Gateway

One OpenAI-compatible endpoint for OpenCode and one dashboard for independently running
Strata servers on Windows, locally or across Tailscale. A single asynchronous Python process
sits in front of any number of Strata servers: it discovers their models, exposes stable
public IDs (`server--model`), proxies chat completions with streaming and tool calls, and
serves a private admin dashboard plus a public read-only listener. It runs independently of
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

Copy-Item gateway.json.example gateway.json   # then edit servers + api_key
strata-gateway --config gateway.json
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
- **Two listeners** — private `:8080` (owner key: generation, admin, dashboard at
  `/admin`) and public read-only `:8085` (anonymous: health, models, overview; no keys,
  addresses, raw errors, prompts or versions in public payloads).

## Development

```powershell
.venv\Scripts\python.exe -m pytest -q                    # 119 tests, ~20 s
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

In progress against the plan: Phases 1–3 partially complete with recorded evidence
(119 tests passing; hot reload and single instance implemented and benchmarked). Tailscale
access control, the embedded native Strata monitor, long-running soak measurements and the
final acceptance report against two real Strata instances remain open.