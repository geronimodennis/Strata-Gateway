# Strata Gateway — installation guide

For per-worker charts, native engine details and changing worker defaults, see [Monitor, About and Settings](implementation/STRATA-MONITOR-API.md). Sign in and select **Details** on a worker. Restarting the gateway clears temporary undo history.

Verified on Windows 11 (build 26200) with Python 3.12, 2026-12-17; the gateway runs on
Windows, Linux and macOS (owner expansion, 22 December 2026) and the test suite runs on all
three in CI. The gateway is a single
asynchronous Python process in front of one or more Strata servers: one OpenAI-compatible
endpoint and admin dashboard on a single listener by default (single-port mode), with
server-side authorization deciding who sees what. It runs independently of inference —
restarting or upgrading the gateway never touches loaded models.

Dependencies: Python standard library + `aiohttp` only. No LiteLLM, no database, no Redis,
no GPU stack, no model weights inside the gateway.

## 1. Requirements

| Item | Requirement |
| --- | --- |
| OS | Windows 10/11, Linux, macOS. The single-instance lock path is platform-specific: `%ProgramData%\Strata-Gateway\gateway.lock` (Windows), `/tmp/strata-gateway.lock` (Linux/macOS). Config watching is event-driven on Windows (`ReadDirectoryChangesW`) and uses an `os.stat` polling fallback on Linux/macOS. |
| Python | 3.12 or newer |
| Network | One free TCP port (default `8080`) in single-port mode. Legacy dual-listener deployments additionally need the explicit `public_read_only_port` (e.g. `8085`). Loopback bind by default; use Tailscale Serve for remote access. |
| Strata servers | At least one reachable Strata server (`http(s)://host:port`). Optional: Tailscale for tailnet servers. |

## 2. Install

Two supported methods. The published PyPI package
([pypi.org/project/strata-gateway](https://pypi.org/project/strata-gateway/)) is the
recommended method for regular users; the GitHub source is for developers, contributors and
users testing unreleased changes.

### 2.1 Install from PyPI (recommended)

Requires Python 3.12 or newer — check with `python --version`. `pip` resolves the single
runtime dependency (`aiohttp`) automatically; nothing else needs installing: no Git, no
source checkout, no development dependencies, no LiteLLM, Redis or database.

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

A dedicated working directory with its own virtual environment is recommended: it keeps
the package, `gateway.json` and any `api_key_env` variables out of the system Python and
out of other projects, and it gives the gateway a stable working directory (see the
configuration lookup below). If PowerShell refuses to run the activation script under its
execution policy, do not weaken a security setting — invoke the virtual environment's
executables directly instead:

```powershell
.\.venv\Scripts\strata-gateway.exe
.\.venv\Scripts\python.exe -m gateway
```

(Linux/macOS equivalents: `./.venv/bin/strata-gateway`, `./.venv/bin/python -m gateway`.)

Verify the installation:

```powershell
python -m pip show strata-gateway
strata-gateway --help
python -m gateway --help
```

### 2.2 Install from GitHub (source)

For developers, contributors and source modifications:

```powershell
git clone https://github.com/geronimodennis/Strata-Gateway.git
cd Strata-Gateway
python -m venv .venv
.venv\Scripts\activate
pip install .
```

On Linux/macOS the same steps with a POSIX shell:

```bash
git clone https://github.com/geronimodennis/Strata-Gateway.git
cd Strata-Gateway
python3 -m venv .venv
source .venv/bin/activate
pip install .
```

`pip install .` installs the `strata-gateway` console script (equivalently:
`uv venv --python 3.12 .venv; uv pip install .`). Running from source without installing
also works:

```powershell
.venv\Scripts\python.exe -m gateway --help
```

### Dependencies

`pip install .` resolves and installs everything — there is no separate dependency step.
For reference, the complete set:

| Purpose | Package | Installed by |
| --- | --- | --- |
| Runtime (HTTP client/server) | `aiohttp>=3.14,<4` | `pip install .` |
| Runtime (transitive, automatic) | `aiohappyeyeballs`, `aiosignal`, `attrs`, `frozenlist`, `idna`, `multidict`, `propcache`, `yarl` (+ `typing-extensions` on Python < 3.13) | pulled in by aiohttp |
| Tests only | `pytest>=9,<10`, `pytest-asyncio>=1.5,<2` | `pip install --group dev .` |

All packages ship prebuilt wheels — no compiler is needed. Manual alternatives:

```powershell
# runtime only (e.g. running from source without installing the package)
pip install "aiohttp>=3.14,<4"

# development environment (tests + benchmarks; requires pip 25.1+)
pip install --group dev .
# or equivalently
pip install pytest pytest-asyncio
```

Not required and deliberately absent: LiteLLM (service, library or registry), any
database/Redis driver, psutil (the resource benchmark uses Win32 calls via `ctypes`),
numpy, and any GPU/inference stack.

## 3. Configure

Copy the sample and edit it — the real config is `gateway.json` and is git-ignored, so it is
never committed:

```powershell
Copy-Item gateway.json.example gateway.json
notepad gateway.json
```

**Where the configuration is looked up.** From a source checkout the default resolves
against the repository root regardless of the working directory. An installed PyPI package
has no project root, so the default is `gateway.json` in the **current working directory** —
run the gateway from the directory that holds your configuration, or pass `--config` with a
relative or absolute path. Keep configuration files in your own working directory; the
installed package under `site-packages` is never written.

The sample ships with the source checkout (`gateway.json.example`); PyPI users can copy it
from the repository or let the first-run wizard create the configuration (section 4).

Key fields:

| Field | Meaning |
| --- | --- |
| `listen` | Bind address. Default `127.0.0.1` (loopback). |
| `port` | The gateway listener: public monitoring + (authenticated) admin and inference. Default `8080`. |
| `public_read_only_port` | **Optional legacy opt-in.** Omitted (the default) selects single-port mode: one listener serves everyone and authorization is decided server-side per request. Setting it explicitly selects the legacy dual-listener deployment: a second, permanently read-only anonymous listener. Must differ from `port`; `null`, booleans and out-of-range values are rejected. |
| `api_key` | The one owner key (top level only). No environment or CLI override, no fallback. |
| `pageTitle` | **Optional.** The title rendered in the browser tab and the page header of every page (unlock, dashboard and public monitoring). Omitted (the default) uses `Strata Gateway`. Must be a non-empty string. Read per request from the live config, so it hot-reloads without a restart; the setup wizard also asks for it. |
| `max_streams_per_client_per_server` | **Optional.** Gateway inference cap per client identity and resolved backend server. All models on one server share the limit; different servers have independent limits. `0` (the default) disables the duplicate gateway cap so Strata Serve controls inference admission. The setup wizard also asks for it explicitly and always writes this canonical key (default `0`). The value hot-reloads for new requests. The legacy key `max_streams_per_ip` is accepted when the canonical key is absent; specifying both is rejected. |
| `discovery_interval_seconds` | **Optional.** The per-worker discovery BASE (seconds): the minimum spacing between catalog probes of one worker and the first retry delay after a failed probe. Default `10`. Healthy workers are probed less often than this base — see the two keys below. |
| `discovery_healthy_interval_seconds` | **Optional.** Catalog interval for a healthy, unchanged worker (seconds). Default `null` → three times the base (30 s with the default base — longer than a fixed 10 s poll), clamped into [`discovery_interval_seconds`, `discovery_max_interval_seconds`]. |
| `discovery_max_interval_seconds` | **Optional.** Upper bound (seconds) for failure backoff and the slow recovery probes of an offline worker. Default `300`. Must be at least `discovery_interval_seconds` — a smaller value is rejected at validation with an error naming both fields. |
| `servers[].name` | Internal label (unique). Sanitized into the approved server display name — published on the public overview and as the server component of readable model IDs (see below); a name that carries infrastructure never becomes a display label (opaque `s_` fallback). The routing label stays an opaque token derived from a dedicated local secret. |
| `servers[].origin` | Strata server base URL (`http://` or `https://`). |
| `servers[].api_key_env` | Name of the environment variable holding that server's key. |
| `servers[].api_key` | Inline server key (alternative to `api_key_env`). |
| `servers[].expected_model` | Opt-in identity guard: the gateway proves the worker's currently loaded model before dispatching (worker check under its model-change lock). A different load answers `409 stale_identity` and an unprovable worker `503 identity_unverified` — never generation with the wrong model — and discovery refreshes. |
| `servers[].models[]` | **Optional.** Per-model policy: `alias` (config-level routing name pinned to this (server, model) pair; unique config-wide), `enabled` (`false` persists an exclusion across rediscovery), `monitor` (`false` opts the model out of telemetry sampling) and `display_name` — the explicitly approved human-readable public label (P1.13). Native Strata is the source of truth for model names: with `display_name` omitted, clients see the native model's own name (the safe native id when the native reports no name). A label that carries infrastructure itself never becomes a public label — it falls back with a local warning. Duplicates across servers are allowed. |

**Adaptive discovery.** After startup each worker is probed on its own
schedule instead of on a fixed tick: healthy workers at
`discovery_healthy_interval_seconds` (default 30 s), failing workers with
exponential backoff from the base up to the maximum (10 → 20 → 40 → 80 →
160 → 300 s with the defaults), and offline workers only slow, bounded
recovery probes — a transient failure never empties the catalog: the
last-known models stay published until one complete successful discovery
response replaces them. Every scheduled delay carries ±20 % jitter so
workers are never probed in synchronized bursts, and a model-identity
mismatch or a recovery triggers one immediate coalesced refresh.
`GET /v1/models` always serves the last coherent snapshot without waiting
on the network. All three keys hot-reload with the config; only the
healthy/backoff schedule of future probes changes — in-flight probes and
published catalogs are unaffected.

**Example** (excerpt — the full sample is `gateway.json.example`):

```json
{
  "api_key": "owner-secret",
  "pageTitle": "Dengero Lab",
  "max_streams_per_client_per_server": 0,
  "servers": [
    {"name": "local", "origin": "http://127.0.0.1:8081",
     "models": [{"id": "qwen4-iq3-s", "display_name": "Qwen4 IQ3"}]}
  ]
}
```

`pageTitle` sets the browser tab and the visible heading immediately after the SVG
logo on both dashboards. On the unlock page, the house icon links to `/`.
`display_name`
is the explicitly approved human-readable label — when set it takes precedence over the
model's native name. Both hot-reload with the config — no restart.

**Aliases.** Choose a unique label such as `fast`. Generated ID formats are reserved
even when their worker is offline: avoid `m_` followed by 16 lowercase base32 characters
(`a-z`, `2-7`), a bare 16-character token, or such a token after a lowercase
hyphenated label. Rename matching aliases before upgrading. A rejected reload keeps
the previous configuration active.

**Appearance and rates.** The dashboard header presents the SVG logo, configured
`pageTitle`, the configuration or public status bubble, **Fleet rates**, **Gateway
settings**, and the right-docked Sign in/Sign out control. **Gateway settings** opens a
modal dialog. Color theme is a segmented toggle (`System` / `Light` / `Dark`) instead of
a dropdown: System follows the system appearance by default, and Light and Dark
synchronize across same-origin tabs when browser storage is available. On the
authenticated dashboard the dialog also contains the owner-only **Allow public
monitoring** checkbox, with the description below the label: "Allow anyone to view
read-only performance metrics, worker availability and approved model and worker names.
Applies gateway-wide to every visitor and survives restarts." Enabling persists the
preference before public access opens; disabling revokes access immediately, and signing
out never changes it. Fleet rates opens a fixed-width table with horizontal scrolling on
small screens. The dashboard waits one second after each poll and allows ten seconds per
request.

**Public model IDs.** The catalog advertises human-readable IDs by default:
`{model-name}-{server-display-name}-{computed-id}` (for example
`qwen4-iq3-xxs-strata-zf13-xqopmnvnutux4cyw`). Each component is normalized
(lowercased, spaces/underscores become hyphens, unsafe characters dropped). The model
component is the sanitized native model name — falling back to the safe native id,
then the approved `display_name` — and the server component is the approved server
display name; the computed suffix is the full secret-derived token (see below). The
opaque `m_…` IDs remain valid routing keys — both forms resolve to the SAME route, and
the catalog carries one entry per route. IDs are routing identifiers, never
credentials.

Secrets: prefer `api_key_env` so keys live outside the file. The gateway **fails closed** —
a missing or empty environment variable aborts startup with a message naming the variable:

```
gateway: servers[1].api_key_env names STRATA_REMOTE_KEY, which is unset or empty
```

Set such variables in the environment that launches the gateway (system/user environment, or
a service wrapper). Never put keys in URLs or browser logs.

**Public identifier secret.** `gateway.json.id-secret` is created next to the config on first
use (git-ignored when it sits beside the repo's `gateway.json`) and holds a dedicated local
secret, independent of the owner key. Every public model ID and server label (`s_…`) carries
an opaque HMAC token over that secret; the readable model ID embeds the same token (with its
`m_` prefix stripped) as its computed suffix, and the opaque `m_…` form stays a valid routing
key. Internal names and paths never surface publicly beyond the approved readable components,
and IDs stay stable across restarts and key rotation. Deleting the file regenerates it (public
IDs change); keep it beside the config to preserve them.

## 4. Run

```powershell
strata-gateway                              # gateway.json in the working directory
strata-gateway --config gateway.json
# or
python -m gateway --config gateway.json
# absolute paths (including spaces) are honoured unchanged:
strata-gateway --config "C:\Strata-Gateway\gateway.json"        # Windows
strata-gateway --config "$HOME/Strata-Gateway/gateway.json"     # Linux / macOS
# more logging while diagnosing:
strata-gateway --config gateway.json --log-level DEBUG
```

`python -m gateway` is the same program as the `strata-gateway` console script and works
identically with the installed PyPI package. To start the gateway again after closing the
terminal or restarting the computer, re-activate the existing virtual environment — no
reinstall is needed — and run `strata-gateway` from the configuration directory (or pass
`--config` with an absolute path).

**First run.** With no `gateway.json`, an interactive run opens the setup wizard:
listen address and ONE gateway port (defaults `127.0.0.1`, `8080` — single-port mode;
no second port is asked for), the owner key (typed masked or generated and shown once),
the page title, the inference limit `max_streams_per_client_per_server` (default `0` =
unlimited at the gateway; Strata Serve controls inference admission), an optional first
server, then a redacted summary — and normal startup continues in the same invocation.
The remaining advanced settings (metrics interval, history, rate limits, timeouts) use
schema defaults; edit `gateway.json` after setup to change them. Legacy dual listeners
remain an explicit `public_read_only_port` edit afterwards. Unattended runs with a missing
config exit `2` and name the interactive command. Existing files are never reset: missing,
empty, unreadable, malformed and invalid are distinguished, and a malformed file offers a
fix-and-retry loop.

**Management CLI** (starts nothing, never takes the instance lock):

```powershell
strata-gateway --status [--json]          # config + running-instance status
strata-gateway --list-models [--verbose] [--json]
strata-gateway --models                   # interactive model menu
strata-gateway --add-model                # register a model (wizard; runs setup
                                          # first when the config is missing)
strata-gateway --edit-model               # alias / enabled / monitoring
strata-gateway --remove-model             # exclude a model (persisted across
                                          # rediscovery; re-registerable)
```

Management writes are serialized per config file under a write lock, detect
external changes, validate the complete candidate and replace the file atomically,
preserving BOM and permission bits. Management exits: `0` success, `1` operation
failed (busy write lock or write conflict), `2` config or usage error.

**Single instance.** Exactly one server instance runs per machine, regardless of config path,
working directory or account. A native OS lock (`%ProgramData%\Strata-Gateway\gateway.lock`
on Windows, `/tmp/strata-gateway.lock` elsewhere) is taken before anything else starts. The
OS releases it when the owning process dies, so a crashed instance never blocks the next one.
Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Normal stop (Ctrl+C or termination). |
| `2` | Configuration error (message names the offending field). |
| `3` | Another instance is already running (the lock path is printed). |
| `4` | The lock itself could not be established (permissions/filesystem) — reported, never bypassed. |

Ctrl+C stops the gateway cleanly; Strata servers keep their loaded models.

## 5. Access

**Single-port mode (default).** One listener serves both public and authenticated clients;
authorization is enforced server-side on every route:

| Client | What it gets on `127.0.0.1:8080` |
| --- | --- |
| Anonymous | Public monitoring ONLY while the owner has enabled **Allow public monitoring** (default OFF): the dashboard page (`GET /dashboard` and `GET /`), `GET /public/overview` and `GET /gateway/public/metrics`, rate-limited per client IP. When OFF these paths answer a disabled notice (browsers) or `401` (API clients). Model discovery (`GET /v1/models`) and `GET /health` stay open regardless of the toggle; protected routes answer `401` (API clients) or the unlock page (browsers). |
| Owner key (`Authorization: Bearer <api_key>`) | The full surface: inference (`POST /v1/chat/completions`), `GET /admin`, `/admin/servers`, `/admin/metrics`, `/admin/config`, `GET /gateway/status`, and the admin dashboard on `/dashboard`. Bypasses the public rate limit and the monitoring toggle. An invalid explicit key answers `401` and is never silently downgraded. |
| Browser session (unlock) | Unlock at `GET/POST /admin/unlock` exchanges the owner key for a short-lived HttpOnly session: monitoring and admin views, but **not** inference — generation requires the bearer key. `GET/POST /admin/logout` revokes the session and returns to public monitoring; sign-out never changes the monitoring toggle. Embedded browsers may use `Origin: null` for sign-out only when they also report `Sec-Fetch-Site: same-origin`; cross-site origins remain rejected. |

**Public monitoring toggle (owner decision, 21 December 2026).** The private dashboard
carries an owner-only **Allow public monitoring** switch — enabling it grants everyone
read-only access, gateway-wide. The state is gateway-wide (every listener and browser
session shares it), persisted in `gateway.state.json` beside the active config — the
owner's `gateway.json` is never written — and fails CLOSED (disabled) when the file is
missing, invalid or corrupted. `GET/POST /admin/state`
(`{"allow_public_monitoring": true|false}`, Origin-validated, strict boolean, atomic
replacement) is the only write path. In legacy dual-listener mode the same state gates
the public listener.

An invalid explicit `Authorization` header answers `401` even when a valid session cookie
is present. Credentials are NOT gated on transport (owner directive, 20 December 2026,
trust-the-network): the gateway accepts the protocol that actually arrives, so loopback,
LAN, VPN-overlay and public peers may unlock and present a bearer over plain HTTP alike —
protecting the wire (Tailscale Serve/Funnel, a VPN, TLS termination) is the deployment's
responsibility, not a gateway precondition. The session cookie's `Secure` flag and the
proxy's image-file URL scheme still mirror the real transport. Forwarding headers
(`X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`) are honored only from a
trusted local ingress (a loopback socket peer — Serve/Funnel or a same-machine reverse
proxy); a direct client's self-asserted chain decides nothing. Private responses carry
`Cache-Control: no-store`.

OpenCode: point an `@ai-sdk/openai-compatible` provider at the gateway, e.g. base URL
`http://127.0.0.1:8080/v1` with the owner key as the API key. Use a model ID exactly as the
gateway advertises it (readable IDs and opaque `m_` tokens both route); IDs are routing
identifiers, never credentials.

**Client examples** (no extra packages needed):

```bash
# model discovery
curl -s http://127.0.0.1:8080/v1/models -H "Authorization: Bearer <owner-key>"

# chat completion (streaming supported)
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <owner-key>" -H "Content-Type: application/json" \
  -d '{"model": "<model-id>", "messages": [{"role": "user", "content": "Hello"}]}'
```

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

For remote access, put the listener behind Tailscale Serve (keep it off Funnel); keep
loopback as the default bind. (Phase 5 of the plan — mapping setup and host checks.)

**Legacy dual-listener mode (explicit opt-in).** Setting `public_read_only_port` (e.g.
`"public_read_only_port": 8085`) keeps the previous deployment shape: a private listener
(`port`) with generation + admin, and a public listener that is permanently read-only and
anonymous — it never accepts unlock or generation, even with a valid owner key (`404`),
and its payloads exclude keys, addresses, raw errors, prompts and versions.

**Migration note.** Older configs that omitted `public_read_only_port` relied on the old
implicit `8085` public listener. Upgrading to this version without the field moves such a
deployment to single-port mode. Before upgrading, inventory your ingress mappings and,
where the separate public port is still required, add `"public_read_only_port": 8085`
explicitly to `gateway.json` to preserve the legacy shape. Listener fields
(`listen`, `port`, `public_read_only_port`, including adding or removing the field) are
**Restart required** — a mode switch activates only on restart.

## 6. Operate

**Config hot reload.** Edit `gateway.json` and save: the gateway watches the file,
debounces bursts by 500 ms, validates the whole file, and swaps the live config atomically.
On Windows the watch is event-driven (`ReadDirectoryChangesW`); on Linux/macOS an `os.stat`
polling fallback (1 s interval) watches the file, so a change applies within roughly 1.5 s.
The owner key, server set (including per-model alias and `display_name` changes), `pageTitle`,
`max_streams_per_client_per_server`, monitoring interval and probe timeout apply live;
the old owner key is invalidated immediately. Listener fields (`listen`, `port`,
`public_read_only_port`) are flagged **Restart required** and are never half-applied.

On an invalid edit nothing changes: the last known good config stays active, and the problems
appear in the terminal and on the private dashboard (`GET /admin/config`) with JSON path, line
and column — never on the public listener. The gateway never writes the config file back.

**Key rotation.** Edit `api_key` in `gateway.json`; it applies live. Stop/edit/restart remains
the conservative procedure. Old keys and sessions fail immediately after the swap.

**Updates (PyPI installation).** Upgrade into the same virtual environment:

```powershell
python -m pip install --upgrade strata-gateway
python -m pip show strata-gateway
python -m pip index versions strata-gateway     # available published versions
python -m pip install strata-gateway==0.2.2     # any specific published version
```

Recommended procedure: (1) stop the running gateway; (2) activate the existing virtual
environment; (3) back up `gateway.json`, `gateway.json.id-secret` and
`gateway.state.json`; (4) upgrade the package; (5) verify the installed version;
(6) restart the gateway with the existing configuration; (7) verify model discovery
(`GET /v1/models`) and the dashboard. Upgrading the package never reinstalls or restarts the
independently running Strata workers. Stopping the gateway can interrupt active proxied
requests, so schedule upgrades accordingly.

**Updates (source installation).** `git pull`, then reinstall into the same virtualenv:

```powershell
.venv\Scripts\activate
pip install .
```

Restart the gateway (Ctrl+C, then start again). Loaded Strata models are untouched.

### Configuration and runtime files

| File | Created by | Contents | Owner-managed? | Back up? | Public? |
| --- | --- | --- | --- | --- | --- |
| `gateway.json` (in the working directory for PyPI installs; repository root for source checkouts) | You (or the first-run wizard) | Listener, owner key, server list, per-model policy, `pageTitle` | Yes — the only write path is editing it (the gateway never writes it back) | Yes | Never share: holds the owner key and server origins |
| `gateway.state.json` (beside the config) | The gateway | The gateway-wide **Allow public monitoring** preference; fails closed when missing/invalid | No — written only through the dashboard toggle (`POST /admin/state`) | Optional (a lost file disables public monitoring until re-enabled) | Not sensitive, but private |
| `gateway.json.id-secret` (beside the config) | The gateway, on first use | Dedicated local secret behind every public model ID and `s_` label | No | Yes — deleting it regenerates it and public model IDs change | Never share |
| `gateway.json.lock` (beside the config) | Management CLI writes | Transient write lock serializing config edits | No | No (transient) | No |
| `%ProgramData%\Strata-Gateway\gateway.lock` (Windows) / `/tmp/strata-gateway.lock` (POSIX) | The running server instance | Machine-wide single-instance lock; released by the OS on crash or Ctrl+C | No | No (transient) | No |

The installed package (`site-packages`) and user configuration are maintained separately:
upgrading, uninstalling and reinstalling never touch the configuration, the identifier
secret or the runtime state file.

## 7. Verify an installation

Package-level verification (both installation methods):

```powershell
python -m pip show strata-gateway     # installed version + dependency list
strata-gateway --help
python -m gateway --help
```

Then the live checks (single-port mode):

```powershell
# the single listener answers (single-port mode)
curl http://127.0.0.1:8080/health
# public model list is reachable and secret-free
curl http://127.0.0.1:8080/v1/models
# admin needs the owner key
curl http://127.0.0.1:8080/admin/servers                  # 401 without key
curl -H "Authorization: Bearer <owner-key>" http://127.0.0.1:8080/admin/servers
# single instance: a second start exits 3 while the first runs
strata-gateway --config gateway.json ; echo $LASTEXITCODE
```

Legacy dual-listener deployments verify both listeners:

```powershell
curl http://127.0.0.1:8080/health                        # private
curl http://127.0.0.1:8085/health                        # public (read-only)
curl -H "Authorization: Bearer <owner-key>" http://127.0.0.1:8085/admin   # 404: read-only
```

Full test suite (developers):

```powershell
.venv\Scripts\python.exe -m pytest -q        # 447 tests, ~70 s
.venv\Scripts\python.exe tools\bench_reload.py --cycles 1000   # reload stress/resource benchmark
```

## 8. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Exit `3`, "another instance is already running" | A gateway is already running on this machine (any config path). Find it in Task Manager (`python`, `strata-gateway`) or stop it. The lock file's existence alone is never the test — only a live lock attempt is. |
| Exit `4` with a permissions message | The lock directory cannot be created/opened (e.g. no write access to `%ProgramData%`). Grant the account write access, or run once elevated so the directory is created, then retry. Never falls back silently. |
| Startup names an `api_key_env` variable | Fail-closed secret check: set that environment variable in the launching environment. |
| `OSError` address in use on 8080/8085 | Another listener owns the port; change `port` / `public_read_only_port` in `gateway.json`. |
| Public listener refuses generation or unlock | By design — the legacy public listener is read-only. Use the private listener (dual mode) or the single listener with the owner key (single-port mode). |
| `401` from `/v1/chat/completions` | Missing or wrong owner key; the key is the top-level `api_key` only (no env/CLI override). A browser session alone does not authorize generation — the bearer key does. |
| `401` despite a valid session cookie | An invalid explicit `Authorization` header is never downgraded — remove the header or correct the key. |
| Models missing from `/v1/models` | Check `GET /admin/servers` for per-server state (`unreachable`, `unauthorized`, `incompatible`, `unloaded`) and `last_error`. Backends that ignore the requested model name are fine — the gateway resolves public IDs (readable IDs or opaque `m_` tokens) itself. |
| Reload did not take effect | Check whether the changed fields are listener fields (Restart required) or whether the file was rejected (problems on the terminal and `GET /admin/config`; last known good stays active). |
| `python -m pip install` reports the project requires Python >= 3.12 | An older interpreter is active. Check `python --version` (or `py -0p` on Windows) and install into a 3.12+ environment — ideally a fresh virtualenv. |
| `python` or `pip` command not found | Use `python3`/`pip3` (Linux/macOS) or the `py` launcher (`py -3.12`) on Windows; or fix PATH. Always install with `python -m pip …` so the package lands in the interpreter you checked. |
| `strata-gateway` not recognized after a successful install | The virtual environment is not activated, or its `Scripts`/`bin` directory is missing from PATH. Activate it, or invoke `.\.venv\Scripts\strata-gateway.exe` (Windows) / `./.venv/bin/strata-gateway` (POSIX) directly. |
| PowerShell refuses `Activate.ps1` (execution policy) | Do not weaken a security setting: run `.\.venv\Scripts\strata-gateway.exe` (or the `python.exe -m gateway` form) directly, or scope an allow rule to the current user. |
| `error: externally-managed-environment` (PEP 668, Linux/macOS) | The system Python is managed by the OS. Create and activate a virtualenv (`python3 -m venv .venv`) and install there; `--break-system-packages` is an escape hatch, not the standard method. |
| Wrong Python environment / several installations | `python -m pip --version` shows which interpreter pip serves; `where python` / `which -a python3` lists candidates. Install with `python -m pip` into the intended one and confirm with `python -m pip show strata-gateway`. |
| No `gateway.json` found | First run in an interactive terminal opens the setup wizard; an unattended run exits `2` naming it. Or point at an existing file with `--config`. |
| Gateway ignores an existing `gateway.json` (PyPI install) | The default config is looked up in the **current working directory**. Run from the directory holding the config, or pass `--config` with an absolute path. |
| Permission error writing the configuration | The management CLI replaces the file atomically; check ownership/ACLs on the working directory. The gateway itself never writes the config back. |
| Upgrade left a broken CLI | Re-run `python -m pip install --upgrade strata-gateway` inside the same virtualenv (never a second environment), then verify with `python -m pip show strata-gateway`. |

## 9. Uninstall

1. Stop the gateway (Ctrl+C, or terminate the process — the OS releases the lock).
2. Remove the package from the virtual environment:

```powershell
python -m pip uninstall strata-gateway
```

`pip` removes the package and its `strata-gateway` console script from that environment
only. Your user files remain untouched: `gateway.json`, `gateway.json.id-secret`,
`gateway.state.json` and the transient lock files. Back up the configuration and the
identifier secret before removing the working directory for good — deleting the secret
regenerates it and every public model ID changes with it.
3. Optionally delete the virtual environment itself (delete the `.venv` directory) if you
   no longer need the environment; delete the lock file
   (`%ProgramData%\Strata-Gateway\gateway.lock` or `/tmp/strata-gateway.lock`) only if you
   will run a different gateway install later — it is recreated on the next start.
4. Strata servers are unaffected throughout.
