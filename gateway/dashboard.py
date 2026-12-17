"""Embedded admin dashboard: one HTML page, no external assets or scripts.

Served on the private listener behind the owner key at ``GET /admin``. It
polls the admin endpoints every two seconds and renders:

- the configuration banner (Valid / Invalid / Reloading) with human-readable
  validation errors, JSON property paths and line/column numbers, plus the
  "Restart required" fields. The banner persists until a successful reload
  clears it automatically.
- server states, registered models and active stream count.

Public listeners expose no dashboard route, and the page never shows API
keys, the raw configuration or backend addresses beyond what the owner-keyed
admin endpoints already return.
"""

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Strata Gateway</title>
<style>
  body { font-family: Consolas, Cascadia Mono, monospace; background: #14161a;
         color: #d7dae0; margin: 2rem; }
  h1 { font-size: 1.15rem; margin-bottom: 0.2rem; }
  .muted { color: #8a919e; font-size: 0.85rem; }
  .banner { padding: 0.6rem 1rem; border-radius: 4px; margin: 1rem 0;
            white-space: pre-wrap; font-size: 0.9rem; }
  .valid { background: #12291a; border: 1px solid #2e7d32; }
  .invalid { background: #2d1517; border: 1px solid #c62828; }
  .reloading { background: #2d2a12; border: 1px solid #f9a825; }
  section { margin-top: 1.2rem; }
  table { border-collapse: collapse; width: 100%; margin-top: 0.4rem; }
  th, td { text-align: left; padding: 0.25rem 0.6rem; border-bottom: 1px solid #2a2e36;
           font-size: 0.85rem; }
</style>
</head>
<body>
<h1>Strata Gateway</h1>
<div class="muted">Private admin listener &mdash; owner key required.</div>
<div id="banner" class="banner reloading">Loading&hellip;</div>
<section><div class="muted" id="meta"></div><div id="servers"></div></section>
<section><div class="muted">Metrics</div><div id="metrics"></div></section>
<script>
(function () {
  "use strict";
  var KEY_NAME = "strata-gateway-key";

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function fetchJson(url) {
    var key = "";
    try { key = sessionStorage.getItem(KEY_NAME) || ""; } catch (e) {}
    return fetch(url, { headers: { "Authorization": "Bearer " + key } })
      .then(function (resp) {
        if (resp.status === 401) {
          var entered = window.prompt("Gateway API key:");
          if (entered !== null) {
            try { sessionStorage.setItem(KEY_NAME, entered); } catch (e) {}
          }
          throw new Error("unauthorized");
        }
        if (!resp.ok) { throw new Error("HTTP " + resp.status); }
        return resp.json();
      });
  }

  function stamp(seconds) {
    if (!seconds) { return "never"; }
    return new Date(seconds * 1000).toLocaleString();
  }

  function renderConfig(cfg) {
    var banner = document.getElementById("banner");
    var lines = [];
    if (cfg.status === "invalid") {
      banner.className = "banner invalid";
      lines.push("[CONFIG] Reload failed \u2014 invalid configuration.");
      (cfg.problems || []).forEach(function (p) {
        var where = p.path ? p.path + ": " : "";
        var pos = p.line ? " (line " + p.line + ", column " + p.column + ")" : "";
        lines.push("[ERROR] " + where + p.message + pos);
      });
      if (cfg.previous_active) {
        lines.push("[INFO] Previous configuration remains active.");
      }
    } else if (cfg.status === "reloading") {
      banner.className = "banner reloading";
      lines.push("[CONFIG] Reloading configuration\u2026");
    } else {
      banner.className = "banner valid";
      lines.push("[CONFIG] Configuration valid. Last reload: " + stamp(cfg.last_success) + ".");
    }
    if ((cfg.restart_required || []).length) {
      lines.push("[INFO] Restart required for: " + cfg.restart_required.join(", ") + ".");
    }
    banner.textContent = lines.join("\n");
    document.getElementById("meta").textContent =
      "Configuration: " + cfg.config_path +
      " | reloads: " + cfg.reloads +
      " | failures: " + cfg.failures +
      " | last failure: " + stamp(cfg.last_failure);
  }

  function renderServers(data) {
    var rows = (data.servers || []).map(function (s) {
      return "<tr><td>" + esc(s.name) + "</td><td>" + esc(s.state) + "</td><td>" +
        s.models.length + "</td><td>" + esc(s.last_error || "") + "</td></tr>";
    }).join("");
    document.getElementById("servers").innerHTML =
      "<table><tr><th>Server</th><th>State</th><th>Models</th><th>Last error</th></tr>" +
      rows + "</table><div class='muted'>Active streams: " + data.active_streams + "</div>";
  }

  function renderMetrics(data) {
    var rows = (data.servers || []).map(function (m) {
      return "<tr><td>" + esc(m.server) + "</td><td>" + esc(m.state) + "</td><td>" +
        (m.live_decode_tok_s === null ? "N/A" : m.live_decode_tok_s.toFixed(1)) +
        "</td><td>" + (m.live_prefill_tok_s === null ? "N/A" : m.live_prefill_tok_s.toFixed(1)) +
        "</td><td>" + esc(m.engine_version || "N/A") + "</td></tr>";
    }).join("");
    document.getElementById("metrics").innerHTML =
      "<table><tr><th>Server</th><th>State</th><th>Decode tok/s</th>" +
      "<th>Prefill tok/s</th><th>Engine</th></tr>" + rows + "</table>";
  }

  function tick() {
    fetchJson("/admin/config").then(renderConfig).catch(function () {});
    fetchJson("/admin/servers").then(renderServers).catch(function () {});
    fetchJson("/admin/metrics").then(renderMetrics).catch(function () {});
  }

  tick();
  setInterval(tick, 2000);
})();
</script>
</body>
</html>
"""