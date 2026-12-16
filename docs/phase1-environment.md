# Phase 1 — Environment record

Verified 2026-12-16. Fill remote-machine rows as each target is inspected (Phase 1, item 1).

## Strata source (upstream)

| Field | Value |
| --- | --- |
| Repo | https://github.com/Niko1221/Strata (cloned to `D:\Development\Strata`) |
| Git revision | `51c71e19b53e8628e2c54809a497d2d75525a7c5` (main, 2026-12-16) |
| Latest tag | `v0.2.32` (HEAD is 19 commits after it: `v0.2.32-19-g51c71e19b`) |
| Layout | `terminal/` = Python CLI + API server (`strata launch`, `strata serve`); `engine/` = C++ inference engine (CUDA/HIP/Metal/SYCL), downloaded per GPU on first start; `app/` = desktop app |
| Terminal deps | `terminal/requirements.txt` pins numpy/jinja2/regex/pyyaml/requests/pillow/psutil (serve/bench only; other CLI commands are stdlib-only) |
| Installed on this host | **No** — no `strata` on PATH, nothing listening on 8080/8081/8085 |

## Target machine: dengero-laptop-1 (this host)

| Field | Value |
| --- | --- |
| Model | ASUS ROG Strix G733QS (ASUSTeK COMPUTER INC.) |
| OS | Windows 11 Pro, build 26200, 64-bit |
| CPU | AMD Ryzen 9 5900HX w/ Radeon Graphics |
| RAM | 33,737,818,112 bytes (~31.4 GiB) — matches the plan's "32 GB Windows host" |
| GPUs | NVIDIA GeForce RTX 3080 Laptop GPU (driver 32.0.16.2147); AMD Radeon(TM) Graphics iGPU (driver 31.0.21921.1000); Parsec Virtual Display Adapter |
| Tailscale | 1.104.7 (commit fb3b9b2964), node `dengero-laptop-1`, 100.78.86.28 |
| Python | 3.15.2 (`C:\Users\geron\AppData\Local\Python\bin\python.exe`), uv 0.12.23 |
| Other | Ollama 0.40.21 running (not a plan target); Strata engine version: n/a (not installed) |

## Other tailnet nodes (candidate target machines — not yet inspected)

| Node | Address | State | Notes |
| --- | --- | --- | --- |
| `rogallyden` | 100.65.143.117 | active, direct | Windows; likely the Radeon 780M (ROG Ally) machine for the plan's custom HIP build — verify |
| `minisformv3` | 100.106.3.72 | active, direct | Windows |
| `den-pc-server` | 100.121.29.50 | offline (44d) | Windows |
| `zf13-dg` | 100.90.52.52 | unknown | Windows |

For each target record: Git revision, Terminal build (`strata --version`), engine version, hardware (CPU/RAM/GPU + driver), and whether it is reached over Tailscale.
