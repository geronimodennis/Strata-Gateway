<p align="center">
  <img src="https://raw.githubusercontent.com/geronimodennis/Strata-Gateway/main/assets/strata-gateway-logo.svg" alt="Strata Gateway" width="96">
</p>

# Strata Gateway

[![PyPI version](https://img.shields.io/pypi/v/strata-gateway.svg)](https://pypi.org/project/strata-gateway/)
[![Python](https://img.shields.io/pypi/pyversions/strata-gateway.svg)](https://pypi.org/project/strata-gateway/)
[![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)](https://pypi.org/project/strata-gateway/)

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

Official package: [pypi.org/project/strata-gateway](https://pypi.org/project/strata-gateway/)

## Quick start

```bash
python -m pip install strata-gateway
strata-gateway
```

Requires Python 3.12 or newer (`python --version` to check). The first run with no
configuration opens an interactive setup (listener, owner key, page title, inference stream
limit and optional first server) and
starts the gateway in the same invocation. Full instructions — configuration fields,
secrets, single-instance behaviour and exit codes, access model, hot reload, key rotation,
verification and troubleshooting — are in
[`docs/installation.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/docs/installation.md).

## Features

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

## Installation

### Option 1 — Install from PyPI (recommended)

The published package is the simplest way to run Strata Gateway. Installing from PyPI does
not require cloning the GitHub repository, installing Git, downloading the source code
manually, installing development dependencies, or installing LiteLLM, Redis or a database —
`pip` resolves the single runtime dependency (`aiohttp`) automatically.

```bash
python -m pip install strata-gateway
```

Verify the installation:

```bash
python -m pip show strata-gateway
strata-gateway --help
```

A dedicated working directory with its own virtual environment is recommended: it keeps
the package, the configuration and any `api_key_env` variables out of your system Python
and out of other projects. The default configuration is looked up as `gateway.json` in the
working directory (see [First-time setup](#first-time-setup)), so run the gateway from the
directory that holds your configuration.

**Windows — PowerShell**

```powershell
mkdir Strata-Gateway
cd Strata-Gateway

python -m venv .venv
.venv\Scripts\Activate.ps1

python -m pip install strata-gateway

strata-gateway
```

**Windows — Command Prompt**

```bat
mkdir Strata-Gateway
cd Strata-Gateway

python -m venv .venv
.venv\Scripts\activate.bat

python -m pip install strata-gateway

strata-gateway
```

**Linux and macOS**

```bash
mkdir -p ~/Strata-Gateway
cd ~/Strata-Gateway

python3 -m venv .venv
source .venv/bin/activate

python -m pip install strata-gateway

strata-gateway
```

If PowerShell refuses to run the activation script (execution policy), skip activation and
invoke the virtual environment's executables directly — no security setting needs to be
weakened:

```powershell
.\.venv\Scripts\strata-gateway.exe
.\.venv\Scripts\python.exe -m gateway
```

(Linux/macOS: `./.venv/bin/strata-gateway` and `./.venv/bin/python -m gateway`.)

### Option 2 — Install from GitHub (source)

Appropriate for developers, contributors, users testing unreleased changes and anyone
modifying the gateway source code:

```bash
git clone https://github.com/geronimodennis/Strata-Gateway.git
cd Strata-Gateway
python -m venv .venv
.venv\Scripts\Activate.ps1        # Windows; POSIX: source .venv/bin/activate

python -m pip install .
strata-gateway
```

Development and testing dependencies stay separate from the runtime install:

```bash
python -m pip install --group dev .     # pytest + pytest-asyncio (pip 25.1+)
python -m pytest -q                     # full suite, ~80 s
```

Running from source without installing also works: `.venv\Scripts\python.exe -m gateway`.

## First-time setup

Run `strata-gateway` (or `python -m gateway`) with no configuration in the working
directory. An interactive terminal opens the setup wizard:

1. **Listener** — bind address and ONE gateway port (defaults `127.0.0.1` and `8080`;
   single-port mode — public monitoring, admin dashboard and model API share the listener,
   credentials checked server-side).
2. **Owner key** — type one masked, or generate one that is displayed once and stored in
   the config.
3. **Page title** — the browser-tab title and page header of every page (optional).
4. **Inference stream limit** — `max_streams_per_client_per_server`, default `0`
   (`0 = unlimited at the gateway; Strata Serve controls inference admission`). A positive
   value limits each client separately on each backend server; all models on one server
   share that server's bucket.
5. **First Strata server** — optional: name, upstream URL, and the upstream key either as
   an environment-variable name or inline; models are discovered from the server's own
   `GET /v1/models`.
6. **Summary and confirmation** — a redacted summary (secrets hidden); confirming writes
   `gateway.json` into the working directory, and normal startup continues in the same
   invocation.

An unattended run with a missing configuration exits `2` naming the interactive command
instead of prompting. Keep configuration files in your own working directory; the installed
package in `site-packages` is never written. Existing files are never reset: missing, empty,
unreadable, malformed and invalid are distinguished, and a malformed file offers a
fix-and-retry loop.

Sanitized example of a valid configuration (the full sample ships as
`gateway.json.example`):

```json
{
  "listen": "127.0.0.1",
  "port": 8080,
  "api_key": "replace-with-your-owner-key",
  "pageTitle": "My Lab",
  "max_streams_per_client_per_server": 0,
  "servers": [
    {"name": "local", "origin": "http://127.0.0.1:8081",
     "models": [{"id": "qwen4-iq3-s", "display_name": "Qwen4 IQ3"}]},
    {"name": "remote", "origin": "https://worker.example.ts.net",
     "api_key_env": "STRATA_REMOTE_KEY"}
  ]
}
```

## Running Strata Gateway

```bash
strata-gateway                              # gateway.json in the working directory
strata-gateway --config gateway.json        # explicit relative path
```

Absolute-path examples:

```powershell
strata-gateway --config "C:\Strata-Gateway\gateway.json"      # Windows
```

```bash
strata-gateway --config "$HOME/Strata-Gateway/gateway.json"   # Linux / macOS
```

`python -m gateway` is the same program (verified with the published PyPI package). After
closing the terminal or restarting the computer, re-activate the existing virtual
environment — no reinstall is needed — and start again from the configuration directory
(or pass `--config` with an absolute path):

```powershell
.venv\Scripts\Activate.ps1      # Windows PowerShell; cmd: .venv\Scripts\activate.bat
source .venv/bin/activate       # Linux / macOS
strata-gateway
```

- **One instance per machine.** A second start exits `3` naming the live instance; the OS
  releases the lock on crash or Ctrl+C. Strata servers keep their loaded models.
- **Hot reload.** Edit `gateway.json` and save: the owner key, server set, per-model policy,
  `max_streams_per_client_per_server` and `pageTitle` apply live; invalid edits keep the
  last known good config; listener fields are flagged *Restart required*.
- **Sign out.** The dashboard uses a POST sign-out with Origin validation. Embedded browsers
  that submit an opaque `Origin: null` are supported only when the browser reports
  `Sec-Fetch-Site: same-origin`; cross-site and mismatched origins remain rejected.
- **Public monitoring** is OFF by default — enable it with the owner-only **Allow public
  monitoring** switch in the dashboard (gateway-wide, persisted in `gateway.state.json`
  beside the config; `gateway.json` is never written by the gateway).

## Accessing the dashboard

With the default loopback listener (`127.0.0.1:8080`):

| Surface | URL |
| --- | --- |
| Dashboard (public page; admin dashboard when signed in) | `http://127.0.0.1:8080/` |
| Administrative sign-in (unlock page) | `http://127.0.0.1:8080/admin/unlock` |
| Public monitoring (when the owner enabled it) | `http://127.0.0.1:8080/dashboard` |
| Model discovery | `http://127.0.0.1:8080/v1/models` |
| OpenAI-compatible base URL | `http://127.0.0.1:8080/v1` |

The actual URLs depend on the configured `listen` and `port`; a remote deployment changes
the host. Anonymous public monitoring appears only while the owner's toggle is enabled;
model discovery and `GET /health` stay open regardless.

## Connecting API clients

Point any OpenAI-compatible client — including OpenCode's `openai-compatible` provider — at
the gateway base URL, use the owner key as the API key, and a model ID exactly as the
gateway advertises it (readable IDs and opaque `m_` tokens both route; IDs are routing
identifiers, never credentials):

```bash
# model discovery
curl -s http://127.0.0.1:8080/v1/models -H "Authorization: Bearer <owner-key>"

# chat completion (streaming supported)
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <owner-key>" -H "Content-Type: application/json" \
  -d '{"model": "<model-id>", "messages": [{"role": "user", "content": "Hello"}]}'
```

Standard-library Python (no extra packages):

```python
import json
import urllib.request

request = urllib.request.Request(
    "http://127.0.0.1:8080/v1/chat/completions",
    data=json.dumps({"model": "<model-id>",
                     "messages": [{"role": "user", "content": "Hello"}]}).encode(),
    headers={"Authorization": "Bearer <owner-key>",
             "Content-Type": "application/json"},
)
answer = json.load(urllib.request.urlopen(request, timeout=120))
print(answer["choices"][0]["message"]["content"])
```

## Managing models

All management commands work against the configuration file and never start listeners or
take the instance lock — with or without a running gateway:

```bash
strata-gateway --status          # configuration + running-instance status (--json)
strata-gateway --list-models     # registered models (--verbose, --json)
strata-gateway --models          # interactive model menu
strata-gateway --add-model       # register a model (wizard; setup first if missing)
strata-gateway --edit-model      # alias / enabled / monitoring (wizard)
strata-gateway --remove-model    # exclude a model (persisted across rediscovery)
```

Writes are serialized per configuration file, detect external changes, validate the whole
candidate and replace it atomically. Management changes hot-reload into a running gateway
where the schema allows it; listener fields remain *Restart required*. No source checkout
is needed for any of it.

## Updating Strata Gateway

```bash
python -m pip install --upgrade strata-gateway
python -m pip show strata-gateway
python -m pip index versions strata-gateway     # available published versions
python -m pip install strata-gateway==0.2.2     # any specific published version
```

Recommended procedure: stop the running gateway; activate the existing virtual environment;
back up `gateway.json`, `gateway.json.id-secret` and `gateway.state.json`; upgrade; verify
the installed version; restart with the existing configuration; verify model discovery and
the dashboard. Upgrading the package never reinstalls or restarts the independently running
Strata workers. Stopping the gateway can interrupt active proxied requests, so schedule
upgrades accordingly.

## Uninstalling

```bash
python -m pip uninstall strata-gateway
```

`pip` removes the package and its console script from the virtual environment. Your
configuration and runtime files remain where they are: `gateway.json`,
`gateway.json.id-secret`, `gateway.state.json` and the lock files. Back up the configuration
and the identifier secret (deleting the secret regenerates public model IDs) before
removing the working directory for good. Delete the virtual environment separately if you
want the environment gone too.

## Documentation

| Document | Contents |
| --- | --- |
| [`docs/installation.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/docs/installation.md) | Verified install/configure/run/operate/troubleshoot guide. |
| [`Strata-Gateway-Plan.md`](https://github.com/geronimodennis/Strata-Gateway/blob/main/Strata-Gateway-Plan.md) | Implementation and release plan; checkboxes and gate evidence recorded inline. |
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
