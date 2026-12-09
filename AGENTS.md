# AGENTS.md

Rules for AI agents and developers. Claude Code reads this file via CLAUDE.md.
Known issues, legacy, audit status: `docs/NOTES.md`. Session state: `docs/PROGRESS.md`.

## Project

Local SOCKS5 client (Python 3.12, stdlib only, target OS: Windows), a
Cloudflare Worker and a browser userscript. All three share one token and
one Worker interface.

- SOCKS5 on `127.0.0.1:1080`. DNS host `*.googlevideo.com`:443 goes
  direct first and switches to the Worker on timeout/reset before the first
  reply (`handle_gv`). Every other TCP destination goes to the Worker only,
  with no direct fallback (`select_socks_route`).
- PAC (`127.0.0.1:8089`) sends only googlevideo to SOCKS5. It is optional:
  `--pac-port 0` disables PAC only, never the routing.
- Console node table (manual route D/W/A, ping) and event log
  `youtube-ws-proxy.log`.

## Project map

Read this first. Open only the files the task needs.

| Path | Role |
|---|---|
| `youtube-ws-proxy.py` | Primary launcher (`from ytws_client import *`) |
| `ytws_client/cli.py` | Args, TOML config, `build_cfg`, PAC server, `amain` |
| `ytws_client/config.py` | `Cfg`, `ConfigurationError`, `validate_worker_url` |
| `ytws_client/routing.py` | Pure: `matches_googlevideo`, `select_socks_route`, `make_pac` |
| `ytws_client/proxy.py` | SOCKS5 parsing, `handle_socks`, `handle_gv`, `race_direct`, `via_worker`, `run_pair`, pumps |
| `ytws_client/decisions.py` | `Decisions`: manual > force-file > TTL cache |
| `ytws_client/worker_ws.py` | RFC 6455 client (`websocket.py` re-exports it) |
| `ytws_client/runtime.py` | `STATS`, `NODES`, `log`, `EventLog`, `emit` |
| `ytws_client/dashboard.py` | Table, keys, ping |
| `ytws_client/diagnostics.py` | `--check`, `worker_health` |
| `ytws_client/policy.py` | Re-exports routing functions for tests |
| `ytws_client/http_connect.py` | HTTP CONNECT config and loopback validation |
| `ytws_client/http_connect_bridge.py` | Loopback HTTP CONNECT listener and tunneling |
| `yt-proxy-worker.js` | Worker: `/ws` (TCP relay), `/gv/` (HTTP), `/diag` |
| `gv-cf.user.js` | Userscript: `/gv/`, `/diag` |
| `tests/` | `unittest` suite |

A change to Worker routes, query parameters (`dst`, `ip`, `port`, `k`, `__k`)
or the `/diag` response in one component requires checking the other two.

## Commands

```bat
python -m compileall -q ytws_client
python -m py_compile youtube-ws-proxy.py
python youtube-ws-proxy.py --help
python -m unittest discover -s tests -p "test_*.py"
node --check yt-proxy-worker.js
python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token TEST_TOKEN --check --host redirector.googlevideo.com
```

- `--check` needs the network. Without access to `workers.dev` it fails in
  `/diag`: that is not a code bug.
- `--help` only proves that the CLI imports. It does not replace compile and tests.
- No linter, formatter or type checker is configured. Do not add one.
- Pure functions: `python -c "import ytws_client as c; print(c.make_pac(['googlevideo.com'],'127.0.0.1',1080))"`

## Code rules

- One module, one responsibility. Put new logic in the module that owns that
  concern, or in a new module.
- New functions: aim for 50 lines or fewer. New files: 300 lines or fewer.
  Do not split or reformat existing code (`proxy.py`, `handle_gv`) as a side
  effect of another task.
- Minimal diff. No unrelated renames, no whole-file reformatting.
- No new dependencies, abstractions or infrastructure files without asking.
- Reuse `run_pair`, `pump_*`, `direct_connect`, `try_open_ws`, `open_ws`,
  `reply_ok`, `Decisions`.
- Indent: 4 spaces (Python), 2 spaces (JS). Neutral English names.
- Comments in English; explain why, not what. Do not mass-translate old
  Russian comments; translate a comment when you touch its line.
- User-facing text (log messages, CLI help, table, README) stays Russian.
- Dense style (semicolons, one-line `if`) exists in `cli.py`, `proxy.py`,
  `dashboard.py`. Do not extend it in new code.
- No stray `print` or debug dumps. With the dashboard on, write only via `log()`.
- Do not swallow exceptions in network paths. `run_pair` logs unexpected
  errors; ordinary disconnects only with `-v`. `EventLog.event` is the one
  intentional exception.
- A new CLI argument must also work from `youtube-ws-proxy.toml` (keys: `-` -> `_`
  via `set_defaults`), be documented in `README.md` and covered by a test.

## Invariants (do not break)

Routing
- Only DNS ATYP + port 443 + googlevideo goes to `handle_gv`. Everything else
  is Worker-only: no `Decisions`, no `gv-bad.txt`, no direct connect, SOCKS
  reply `4` on failure.
- Priority for googlevideo: manual `D`/`W` > force-file > TTL cache > Direct First.
- Manual `D`/`W` never switches path automatically: every fallback branch in
  `handle_gv` checks `cfg.dec.is_manual(host)`.
- A browser-side read error is not a node failure: no switch to Worker, no
  `direct` mark. Mark `direct` only after a real reply (`cx["got"]`).

Tunnels
- Bytes in `first` must reach the Worker in `via_worker`. If the replay buffer
  exceeds `REPLAY_MAX`, do not switch; drop the connection.
- Close everything opened before `SOCKS_OK` (`ws`, `rw`) via `reply_ok`.
- `STATS["active"]` and `nd["active"]` change in `try/finally`; `cx` is removed
  from `nd["cx"]` in `finally`.
- Wrap `transport.abort()` / `close()` in `try/except` (double close).
- `run_pair` directions finish independently: bounded drain, EOF via
  `write_eof()`. Do not return to immediate cancel.
- `run_pair` must not impose a timeout on the first completed direction; use
  `drain_timeout` only after one direction has completed and while its peer drains.
- A live direction must outlive `drain_timeout` if the peer remains active.

Security
- Worker URL is HTTPS only; TLS verification stays on. The client forwards
  encrypted bytes only and never replaces or decrypts certificates.
- `--listen` accepts loopback only.
- HTTP CONNECT bind validation must accept IPv4-mapped loopback addresses
  (`::ffff:127.0.0.0/104`) and reject every non-loopback bind.
- Worker: every route except `/` passes `gate()`. `/ws` accepts valid DNS names
  and connects only to validated public A/AAAA results; literal IPs require a
  non-empty `TCP_IP_CIDRS` (empty = all IPs denied; deny ranges always win).
  No `101` before `socket.opened` succeeds. `/gv/` query is not re-encoded;
  client cookies are never forwarded.
- Worker deny-list parsing must fail loudly on invalid entries. IPv4-mapped IPv6
  addresses must also be checked through the IPv4 deny rules; deny 6to4,
  Teredo and other transition ranges explicitly.
- Userscript: no `innerHTML` (Trusted Types); `localStorage` keys `gvcf.v1`,
  `gvcf.mode` need a migration before renaming; `WORKER`/`TOKEN` stay placeholders.
- Userscript console API must not export `CFG` or `TOKEN`; expose only
  non-secret configuration and operational state. With `@grant none`, page
  scripts can read `window.gvCf`.

## Tests

- Standard `unittest`, files `tests/test_*.py`. Deterministic: no live Worker,
  no real tokens, no public services.
- Bug fix: add a regression test that uses the real class, not a stub.
- New routing, protocol or security logic: add unit tests, including negative cases.
- Network paths: use local fakes (see `tests/test_half_close.py`).
- Assert observable behavior, not only that code runs.
- Worker and userscript have no automated tests yet. Do not claim they are covered.

## Before finishing

1. Run compile, `--help` and the full test suite. Report the real counts.
2. Re-read your diff: leftover debug, double close, leaked counters, a
   fallback that ignores manual mode, IPv4/IPv6.
3. Check the result against the task. Update `README.md` for any change in
   keys, CLI parameters or Worker routes.
4. State what was not verified: browser (PAC or SOCKS5, QUIC off), real Worker,
   Windows console (`msvcrt`), `node --check`.

## Long tasks

- Keep `docs/PROGRESS.md`: done, verified, next, decisions, open questions.
- Update it after each milestone, not only at the end.
- If the context is getting full, save state there and stop.

## Boundaries

Ask first:
- changing the `/ws` protocol or query parameters;
- the domain filter or the port 443 rule;
- Worker allowlists, TLS behavior, new dependencies, deleting files.

Never:
- put a real token in files, commands, logs, tests or comments;
- publish `youtube-ws-proxy.toml`, `gv-bad.txt`, `*.log` or remove them from
  `.gitignore`; do not paste `gv-bad.txt` into docs;
- allow an HTTP Worker URL, disable certificate checks or bind `--listen`
  to a non-loopback address;
- widen domain or network permissions without an explicit request.

If a real token shows up in a file, history or command output, replace it
and restart with a new one.

## Roadmap

HTTP CONNECT bridge to the local SOCKS5 (implemented). Separate loopback
listener, off by default, configurable via `--http-connect-port` (TOML key
`http_connect_port`, `0` disables it). Takes `CONNECT host:port`, opens SOCKS5
CONNECT to the existing server and relays both ways. Handles HTTP and SOCKS5
errors, cancellation, closing both streams, IPv4/IPv6. Plain HTTP requests
(non-CONNECT) are rejected. Destination routing stays in `handle_socks`. See
`ytws_client/http_connect.py` and `ytws_client/http_connect_bridge.py`.

## Language

- Code, comments, agent docs: English.
