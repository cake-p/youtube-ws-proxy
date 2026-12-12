# ARCHITECTURE

Code map for agents and developers. Read it before each task and update it in the same change whenever files,
modules or public functions move. Rules and invariants: `AGENTS.md`. Known issues: `docs/TECH_NOTES.md`.

## Components

Three programs share one Worker interface (routes and parameters are listed in "Worker interface").

| Component | File(s) | Runs on | Job |
|---|---|---|---|
| SOCKS5 client | `youtube-ws-proxy.py`, `ytws_client/` | the user's Windows PC (Python 3.12, stdlib only) | local SOCKS5/PAC/HTTP CONNECT front, routing, dashboard |
| Worker | `yt-proxy-worker.js` | Cloudflare Workers | `/ws` TCP relay, `/gv/` HTTP relay, `/diag` |
| Userscript | `gv-cf.user.js` | the browser, on `*.youtube.com` | routes googlevideo `fetch`/XHR through `/gv/` when direct fails |

```
app/browser --SOCKS5--> 127.0.0.1:1080  handle_socks
                          |- googlevideo DNS name, port 443 -> handle_gv
                          |     |- direct to the node  (race_direct)
                          |     '- no reply/reset -> Worker  (via_worker)
                          '- everything else -> Worker only  (via_worker)
Worker path:  client --WebSocket /ws?dst=HOST&port=N&k=TOKEN--> Worker --TCP (TLS passes through)--> destination
browser --PAC--> 127.0.0.1:8089   googlevideo -> SOCKS5, everything else DIRECT   (make_pac, handle_pac)
optional: app --HTTP CONNECT--> loopback bridge --SOCKS5--> 127.0.0.1:1080        (HttpConnectBridge)
YouTube page + userscript --fetch/XHR--> Worker /gv/HOST/videoplayback?...&__k=GV_TOKEN --> googlevideo
```

## Python package `ytws_client/`

Entry: `youtube-ws-proxy.py` does `from ytws_client import *` and calls `main()` (`cli.py`), which runs `amain`.

| Module | Responsibility | Imports from the package |
|---|---|---|
| `cli.py` | argparse + TOML config, `build_cfg`, PAC server (`handle_pac`), listeners, `amain`, `main` | config, dashboard, decisions, diagnostics, http_connect, http_connect_bridge, proxy, routing, runtime, setup_help |
| `config.py` | `Cfg` (plain attribute bag), `ConfigurationError`, `validate_worker_url` (HTTPS only) | none |
| `routing.py` | pure policy: `matches_googlevideo`, `select_socks_route`, `make_pac` | none |
| `proxy.py` | SOCKS5 handshake (`read_handshake`, `handle_socks`), `handle_gv`, `race_direct`, `via_worker`, `run_pair`, pumps, `open_ws`/`try_open_ws` | routing, runtime, worker_ws |
| `decisions.py` | `Decisions`: manual `D`/`W` > force-file (`gv-bad.txt`) > TTL cache | runtime |
| `worker_ws.py` | RFC 6455 client (`WebSocket`: handshake, masking, frames, close) | runtime |
| `runtime.py` | shared state (`STATS`, `NODES`, `EVENTS`), `log`/`vlog`, `EventLog`, `emit`, `host_loggable`, `conn_end`, `prune_nodes` | routing |
| `dashboard.py` | table rendering, key reader (`read_key`, `LAYOUT_KEYS`), node ping, `handle_dashboard_key` | console_fit, routing, runtime |
| `console_fit.py` | pure ANSI-aware `clip_line`, `wrap_line`, `visible_len` | none |
| `diagnostics.py` | `--check`: `http_get`, `status_code`, `decode_body`, `parse_diag`, `tls_probe`, `direct_probe`, `run_check`, `worker_health` | proxy, runtime |
| `http_connect.py` | HTTP CONNECT parsing and validation, `is_loopback_bind`, `socks5_connect` client | config, proxy |
| `http_connect_bridge.py` | `HttpConnectBridge` listener and `relay_http_connect` | config, http_connect, proxy, runtime |
| `setup_help.py` | first-run message, `generate_tokens` (`TOKEN_LENGTH`) | none |
| `__init__.py` | flat re-export facade (see below) | all |
| `policy.py`, `websocket.py` | legacy re-export shims, scheduled for removal (see `docs/TECH_NOTES.md`) | routing / worker_ws, runtime |

Dependency direction: `config`, `routing`, `console_fit`, `setup_help` are leaves; `cli.py` is the top. A module
must not import one that sits above it. No cycles.

Facade: `ytws_client/__init__.py` re-exports a flat API. The launcher uses `from ytws_client import *` and tests
use `import ytws_client as client`. A function that the launcher or tests need must be exported there. Mutable
module state (`ELOG`, `DASH`, `VERBOSE`, `EVENTS_SCOPE`, `SELECTED_HOST`, `DASH_HOSTS`, `KEY_QUEUE`,
`KEY_READER_STARTED`) is served through `__getattr__` so callers read the live value.

### Configuration and state

- Precedence: CLI arguments > `youtube-ws-proxy.toml` next to the launcher (`--config`; keys `-` -> `_` through
  `set_defaults`) > argparse defaults. Defaults: SOCKS5 `127.0.0.1:1080`, `--pac-port 8089` (`0` = off),
  `--http-connect-port 0` (off), `--direct-timeout 3.0`, automatic direct retry enabled,
  `--ttl 600`.
- Local files, all git-ignored: `youtube-ws-proxy.toml`, `gv-bad.txt` (force-file), `youtube-ws-proxy.log`.
- Runtime state: `STATS` (global counters), `NODES` (per-host dict from `new_node_stats`, bounded by `NODES_MAX`),
  `Decisions` (in `cfg.dec`), `EventLog` (rotating file), `EVENTS` (dashboard ring buffer).

### Flows

1. **Accept.** `handle_socks` reads the greeting and request through `read_handshake` (timeout
   `SOCKS_HANDSHAKE_TIMEOUT`), validates the destination, then `select_socks_route` returns `googlevideo-auto` or
   `worker`. Failures reply with a SOCKS error code (`socks_err`).
2. **Worker-only.** `try_open_ws` opens the `/ws` WebSocket (`open_ws`), `reply_ok` answers `SOCKS_OK`,
   `via_worker` runs `run_pair` between the browser socket and the WebSocket (`pump_tcp_to_ws`, `pump_ws_to_tcp`).
3. **googlevideo.** `handle_gv` asks `Decisions.get(host)`: `worker` goes to `via_worker`; if
   `--auto-direct-retry` is enabled, after an automatic Worker route transfers 5 MiB for a node, the next new
   connection retries direct. Disable with `--no-auto-direct-retry` or `auto_direct_retry = false` in TOML.
   Manual `W` and force-file
   routes do not retry. Manual `direct` or an automatic attempt goes to `race_direct`, which buffers up to
   `REPLAY_MAX` bytes and watches for the first reply. No reply within `--direct-timeout` or a reset switches to
   `via_worker` and replays the buffer; a successful reply is recorded as `direct` in `Decisions`. More than
   `REPLAY_MAX` before a reply is a `stall` (drop the connection and mark the node `worker`). A failed direct
   retry waits for another 5 MiB through the Worker before the next attempt; active tunnels are never rerouted.
4. **HTTP CONNECT bridge.** `HttpConnectBridge` parses the request (`parse_http_connect_request`), connects to the
   local SOCKS5 with `socks5_connect`, answers `200` and relays (`relay_http_connect`, `run_pair`). Routing stays in
   `handle_socks`.
5. **Observability.** `log`/`vlog` write to the console or the dashboard ring buffer; `emit` and `conn_end` write
   events to the log file (`host_loggable` decides which hosts are named); `dashboard` renders `NODES` and `STATS`.
6. **Diagnostics.** `--check` runs `run_check`: TLS probe, `/diag` through `http_get`, direct probe of a googlevideo
   host. `amain` starts `worker_health` as a background task that produces the Worker state line.

## Worker `yt-proxy-worker.js`

Entry: `export default { fetch }` routes `/` (`ok <VERSION>`), `/ws`, `/diag`, `/gv/...`, otherwise `404`.

| Area | Functions |
|---|---|
| Config | `makeCfg` (env parsing, fails loudly), `parsePorts`, `parseIdleSeconds`, `portAllowed` |
| Auth and CORS | `presentedKey`, `authorized`, `safeEqual`, `gate`, `corsHeaders`, `deny` |
| `/gv/` | `handleGv`: validates host (`GV_HOST`) and path (`GV_PATH`), forwards allowed headers, tags the answer with `x-gv-via` |
| IP policy | `parseIp`, `parseCidrs`, `formatIp`, `cidrContains`, `DENIED_IP_CIDRS`, `ipDenied`, `ipAllowed`, `isValidDnsName` |
| `/ws` | `resolveTcpTarget` (DNS-over-HTTPS, A and AAAA), `openTcp`, `handleTcp` (WebSocketPair, pumps, idle timer, queue cap) |
| `/diag` | `handleDiag` (cached egress IP lookup) |

Environment: `TOKEN` (secret, required), `GV_TOKEN`, `ALLOWED_ORIGINS`, `TCP_IP_CIDRS`, `TCP_PORTS`,
`TCP_IDLE_SECONDS`. Setup steps are in the file header and in `README.md`.

### Worker interface (check all three components when it changes)

| Route | Auth | Parameters | Used by | Notes |
|---|---|---|---|---|
| `/` | none | none | humans | `ok <version>` |
| `/ws` (WebSocket) | `TOKEN` | `dst` or `ip`, `port`, `k` or `__k` | client | binary frames = TCP bytes; `101` only after the TCP socket opened |
| `/gv/<host>/videoplayback...` | `TOKEN` or `GV_TOKEN` | `__k` (also `k`) | userscript | upstream answers carry `x-gv-via: cf-worker`, exposed through CORS |
| `/diag` | `TOKEN` or `GV_TOKEN` | `__k` | `--check`, userscript | JSON: `ok`, `version`, `modes`, `colo`, `country`, `client_ip`, `egress_ip` |

## Userscript `gv-cf.user.js`

One IIFE, `@grant none`, sections in file order: settings (`CFG`: `WORKER`, `TOKEN` = the scoped `GV_TOKEN`, `MODE`, timeouts, `XHR_ON_STALL`), decision
storage (`st`, `save`, `mergeStored`, `getDec`, `setDec`, `pick`), helpers (`parseGv`, `workerUrl`), node and request
tracking (`node`, `startRq`, `rqHead`, `rqData`, `rqEnd`), error handling (`workerHttpError`, `onStall`), fetch
(`wrapBody`, `doFetch`, `gvFetch`, the `window.fetch` wrapper), XHR wrapper, Worker state (`checkWorker`), table and
panel UI (`rows`, `lines`, `render`, `buildUI`), console API `window.gvCf`. Storage keys: `gvcf.v1` (decisions),
`gvcf.mode`.

## Tests `tests/` (182 tests, `unittest`)

| File | Covers |
|---|---|
| `test_route_policy.py` | `routing.py` policy; `handle_gv` Worker/direct choices, automatic retry threshold and manual/force-file exclusions |
| `test_replay_overflow.py` | `handle_gv` overflow: healthy reply, real stall, manual direct |
| `test_half_close.py` | `run_pair` half-close and drain behavior |
| `test_client_robustness.py` | handshake timeout, drain after EOF, listener config errors, `NODES` pruning, `/diag` parsing |
| `test_log_privacy.py` | `host_loggable`, `emit`, `SOCKS_ROUTE` logging, no local DNS for other hosts |
| `test_http_connect_bridge.py` | config loading, CONNECT parsing, bridge lifecycle, loopback validation, hostname rules |
| `test_worker_url.py` | `validate_worker_url` |
| `test_first_run_and_console.py` | first-run hint, token generation (length vs the Worker minimum), retry CLI/TOML config, key layouts, console fit, legacy removal |
| `test_console_stats.py` | events filter and its config, traffic counters, bridge status line |

The Worker and the userscript have no automated tests in the repository.

## Where a change goes

| Change | Edit | Also |
|---|---|---|
| CLI argument | `cli.py` (`parse_args`, `build_cfg`) | TOML key, `README.md`, a test |
| Routing rule | `routing.py`, `handle_socks`, `handle_gv` | invariants in `AGENTS.md`, `test_route_policy.py` |
| Worker route or parameter | `yt-proxy-worker.js` | client, userscript, "Worker interface" above, `README.md` |
| Dashboard key or line | `dashboard.py` (`LAYOUT_KEYS`), `console_fit.py` | width tests |
| Log event | `runtime.emit`, `host_loggable` | `test_log_privacy.py` |
| Public function used by the launcher or tests | its module | export in `__init__.py` |
