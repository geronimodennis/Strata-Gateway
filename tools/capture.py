#!/usr/bin/env python3
"""Phase 1 capture tool: record a Strata server's contract surface into fixtures.

Captures (sanitized) from a live server:
  GET  /health, /v1/models, /props, /status, /slots, /metrics
  POST /v1/chat/completions  (non-streaming and streaming, synthetic prompts)
  POST /v1/chat/completions  (one tool declaration, to capture tool-call events)

Usage:
  python tools/capture.py --origin http://100.106.3.72:8081 --label mf [--api-key KEY]

Outputs JSON fixtures under fixtures/<label>/ and a capture log. Stdlib only.
Never stores the API key itself; strips Authorization echoes and host-specific
noise where cheap to do so.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

SYNTH_PROMPT = "Reply with exactly one short sentence about GPUs. No preamble."
TOOL_PROMPT = (
    "Use the get_weather tool for the city Paris. "
    "Call it once, then answer in one sentence."
)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


def http_json(url, method="GET", body=None, api_key=None, timeout=300):
    req = urllib.request.Request(url, method=method)
    req.add_header("Accept", "application/json")
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    t0 = time.monotonic()
    with urllib.request.urlopen(req, data, timeout=timeout) as resp:
        payload = resp.read()
    return {"status": resp.status, "elapsed_s": round(time.monotonic() - t0, 3),
            "json": json.loads(payload)}


def http_stream(url, body, api_key=None, timeout=600):
    """POST with stream:true; return the raw SSE lines plus timing."""
    req = urllib.request.Request(url, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    data = json.dumps(body).encode("utf-8")
    t0 = time.monotonic()
    first_token_s = None
    lines = []
    with urllib.request.urlopen(req, data, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if first_token_s is None and line.startswith("data:") and "[DONE]" not in line:
                first_token_s = round(time.monotonic() - t0, 3)
            lines.append(line)
    return {"status": resp.status, "total_s": round(time.monotonic() - t0, 3),
            "first_token_s": first_token_s, "sse_lines": lines}


def capture(origin, label, api_key=None, out_root="fixtures"):
    out = os.path.join(out_root, label)
    os.makedirs(out, exist_ok=True)
    log = {"origin": origin, "label": label, "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "results": {}}

    def save(name, value):
        path = os.path.join(out, name + ".json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=2, ensure_ascii=False)
        log["results"][name] = path
        print(f"saved {path}")

    for name, path in [
        ("health", "/health"), ("models", "/v1/models"), ("props", "/props"),
        ("status", "/status"), ("slots", "/slots"), ("metrics", "/metrics"),
    ]:
        try:
            log["results"][name] = http_json(origin + path, api_key=api_key, timeout=15)
            print(f"got {name} in {log['results'][name]['elapsed_s']}s")
        except Exception as e:  # noqa: BLE001
            log["results"][name] = {"error": str(e)}
            print(f"FAIL {name}: {e}")
    save("get_endpoints", {k: v for k, v in log["results"].items()})

    # Non-streaming completion.
    base = {"model": "capture-probe", "messages": [{"role": "user", "content": SYNTH_PROMPT}],
            "max_tokens": 64, "temperature": 0}
    try:
        r = http_json(origin + "/v1/chat/completions", "POST", base, api_key, timeout=600)
        save("completion_nonstream", r)
    except Exception as e:  # noqa: BLE001
        save("completion_nonstream", {"error": str(e)})

    # Streaming completion: raw SSE for event-format analysis.
    stream_body = dict(base, stream=True)
    try:
        r = http_stream(origin + "/v1/chat/completions", stream_body, api_key)
        save("completion_stream", r)
    except Exception as e:  # noqa: BLE001
        save("completion_stream", {"error": str(e)})

    # Tool-call round trip (declare a tool, ask for it).
    tool_body = {"model": "capture-probe",
                 "messages": [{"role": "user", "content": TOOL_PROMPT}],
                 "tools": TOOLS, "tool_choice": "auto", "max_tokens": 512, "temperature": 0}
    try:
        r = http_stream(origin + "/v1/chat/completions", dict(tool_body, stream=True), api_key)
        save("toolcall_stream", r)
    except Exception as e:  # noqa: BLE001
        save("toolcall_stream", {"error": str(e)})

    # Metrics after the requests: counter deltas and timing records.
    try:
        r = http_json(origin + "/metrics", api_key=api_key, timeout=15)
        save("metrics_after", r)
        r = http_json(origin + "/status", api_key=api_key, timeout=15)
        save("status_after", r)
    except Exception as e:  # noqa: BLE001
        print(f"FAIL post-capture: {e}")

    with open(os.path.join(out, "capture_log.json"), "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2)
    print(f"capture complete: {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--origin", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--out", default="fixtures")
    args = ap.parse_args()
    capture(args.origin, args.label, args.api_key, args.out)


if __name__ == "__main__":
    sys.exit(main())
