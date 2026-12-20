# Strata Gateway — installation guide

For per-worker charts, native engine details and changing worker defaults, see [Monitor, About and Settings](implementation/STRATA-MONITOR-API.md). Sign in and select **Details** on a worker. Restarting the gateway clears temporary undo history.

Verified on Windows 11 (build 26200) with Python 3.12, 2026-12-17. The gateway is a single
asynchronous Python process in front of one or more Strata servers: one OpenAI-compatible
endpoint and admin dashboard on a single listener by default (single-port mode), with
server-side authorization deciding who sees what. It runs independently of inference —
restarting or upgrading the gateway never touches loaded models.

Dependencies: Python standard library + `aiohttp` only. No LiteLLM, no database, no Redis,
no GPU stack, no model weights inside the gateway.

## 1. Requirements

| Item | Requirement |
| --- | --- |
| OS | Windows 10/11 (target platform). Linux/macOS also work; the single-instance lock path differs (`/tmp/strata-gateway.lock`). |
| Python | 3.12 or newer |
| Network | One free TCP port (default `8080`) in single-port mode. Legacy dual-listener deployments additionally need the explicit `public_read_only_port` (e.g. `8085`). Loopback bind by default; use Tailscale Serve for remote access. |
| Strata servers | At least one reachable Strata server (`http(s)://host:port`). Optional: Tailscale for tailnet servers. |

## 2. Install

From a clone of this repository:

```powershell
git clone https://github.com/geronimodennis/Strata-Gateway.git
cd Strata-Gateway
python -m venv .venv
.venv\Scripts\activate
pip install .
```

`pip install .` installs the `strata-gateway` console script (equivalently:
`uv venv --python 3.12 .venv; uv pip install .`). Verify:

```powershell
strata-gateway --help
```

Running from source without installing also works:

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

Key fields:

| Field | Meaning |
| --- | --- |
| `listen` | Bind address. Default `127.0.0.1` (loopback). |
| `port` | The gateway listener: public monitoring + (authenticated) admin and inference. Default `8080`. |
| `public_read_only_port` | **Optional legacy opt-in.** Omitted (the default) selects single-port mode: one listener serves everyone and authorization is decided server-side per request. Setting it explicitly selects the legacy dual-listener deployment: a second, permanently read-only anonymous listener. Must differ from `port`; `null`, booleans and out-of-range values are rejected. |
| `api_key` | The one owner key (top level only). No environment or CLI override, no fallback. |
| `pageTitle` | **Optional.** The title rendered in the browser tab and the page header of every page (unlock, dashboard and public monitoring). Omitted (the default) uses `Strata Gateway`. Must be a non-empty string. Read per request from the live config, so it hot-reloads without a restart; the setup wizard also asks for it. |
| `servers[].name` | Internal label (unique). Never published: public identifiers are opaque tokens derived from a dedicated local secret (see below). |
| `servers[].origin` | Strata server base URL (`http://` or `https://`). |
| `servers[].api_key_env` | Name of the environment variable holding that server's key. |
| `servers[].api_key` | Inline server key (alternative to `api_key_env`). |
| `servers[].expected_model` | Opt-in identity guard: the gateway proves the worker's currently loaded model before dispatching (worker check under its model-change lock). A different load answers `409 stale_identity` and an unprovable worker `503 identity_unverified` — never generation with the wrong model — and discovery refreshes. |

Secrets: prefer `api_key_env` so keys live outside the file. The gateway **fails closed** —
a missing or empty environment variable aborts startup with a message naming the variable:

```
gateway: servers[1].api_key_env names STRATA_REMOTE_KEY, which is unset or empty
```

Set such variables in the environment that launches the gateway (system/user environment, or
a service wrapper). Never put keys in URLs or browser logs.

**Public identifier secret.** `gateway.json.id-secret` is created next to the config on first
use (git-ignored when it sits beside the repo's `gateway.json`) and holds a dedicated local
secret, independent of the owner key. Every public model ID (`m_…`) and server label (`s_…`)
is an opaque HMAC token over that secret, so internal names and paths never surface publicly,
and IDs stay stable across restarts and key rotation. Deleting the file regenerates it (public
IDs change); keep it beside the config to preserve them.

## 4. Run

```powershell
strata-gateway --config gateway.json
# or
python -m gateway --config gateway.json
# more logging while diagnosing:
strata-gateway --config gateway.json --log-level DEBUG
```

**First run.** With no `gateway.json`, an interactive run opens the setup wizard:
listen address and ONE gateway port (defaults `127.0.0.1`, `8080` — single-port mode;
no second port is asked for), the owner key (typed masked or generated and shown once),
an optional first server, then a redacted summary — and normal startup continues in the
same invocation. Legacy dual listeners remain an explicit `public_read_only_port` edit
afterwards. Unattended runs with a missing config exit `2` and name the interactive
command. Existing files are never reset: missing, empty, unreadable, malformed and invalid
are distinguished, and a malformed file offers a fix-and-retry loop.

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
| Anonymous | Public monitoring only: `GET /health`, `GET /v1/models`, `GET /public/overview`, `GET /gateway/public/metrics`, and the public page `GET /dashboard` (and `GET /`) with an unlock link. Rate-limited per client IP. Protected routes answer `401` (API clients) or the unlock page (browsers). |
| Owner key (`Authorization: Bearer <api_key>`) | The full surface: inference (`POST /v1/chat/completions`), `GET /admin`, `/admin/servers`, `/admin/metrics`, `/admin/config`, `GET /gateway/status`, and the admin dashboard on `/dashboard`. Bypasses the public rate limit. An invalid explicit key answers `401` and is never silently downgraded. |
| Browser session (unlock) | Unlock at `GET/POST /admin/unlock` exchanges the owner key for a short-lived HttpOnly session: monitoring and admin views, but **not** inference — generation requires the bearer key. `GET/POST /admin/logout` revokes the session and returns to public monitoring. |

An invalid explicit `Authorization` header answers `401` even when a valid session cookie
is present. Remote credential transmission requires HTTPS (Tailscale Serve/Funnel);
loopback clients are exempt, and the rule applies in BOTH single-port and legacy dual
mode — a bearer key or session cookie arriving from a non-loopback peer over an
unverified transport is refused with `403 remote_credentials_require_https` before any
credential is evaluated, and a remote plain-HTTP unlock is refused at the unlock page.
Forwarding headers (`X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`) are
honored only from a trusted local ingress (a loopback socket peer — Tailscale
Serve/Funnel or a same-machine reverse proxy); a direct remote client's self-asserted
chain decides nothing. Private responses carry `Cache-Control: no-store`.

OpenCode: point an `@ai-sdk/openai-compatible` provider at the gateway, e.g. base URL
`http://127.0.0.1:8080/v1` with the owner key as the API key.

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

**Config hot reload.** Edit `gateway.json` and save: the gateway watches the file natively,
debounces bursts by 500 ms, validates the whole file, and swaps the live config atomically.
The owner key, server set, monitoring interval, probe timeout and alias changes apply live;
the old owner key is invalidated immediately. Listener fields (`listen`, `port`,
`public_read_only_port`) are flagged **Restart required** and are never half-applied.

On an invalid edit nothing changes: the last known good config stays active, and the problems
appear in the terminal and on the private dashboard (`GET /admin/config`) with JSON path, line
and column — never on the public listener. The gateway never writes the config file back.

**Key rotation.** Edit `api_key` in `gateway.json`; it applies live. Stop/edit/restart remains
the conservative procedure. Old keys and sessions fail immediately after the swap.

**Updates.** `git pull`, then reinstall into the same virtualenv:

```powershell
.venv\Scripts\activate
pip install .
```

Restart the gateway (Ctrl+C, then start again). Loaded Strata models are untouched.

## 7. Verify an installation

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
.venv\Scripts\python.exe -m pytest -q        # 119 tests, ~20 s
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
| Models missing from `/v1/models` | Check `GET /admin/servers` for per-server state (`unreachable`, `unauthorized`, `incompatible`, `unloaded`) and `last_error`. Backends that ignore the requested model name are fine — the gateway resolves public IDs (opaque `m_` tokens) itself. |
| Reload did not take effect | Check whether the changed fields are listener fields (Restart required) or whether the file was rejected (problems on the terminal and `GET /admin/config`; last known good stays active). |

## 9. Uninstall

1. Stop the gateway (Ctrl+C, or terminate the process — the OS releases the lock).
2. Optionally delete `%ProgramData%\Strata-Gateway\gateway.lock` (Windows) or
   `/tmp/strata-gateway.lock` (POSIX); it is recreated on the next start.
3. Delete the virtualenv and the repository directory.
4. Strata servers are unaffected throughout.
