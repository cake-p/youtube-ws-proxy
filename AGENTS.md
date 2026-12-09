# AGENTS.md

Rules for AI agents and developers (Claude Code loads this via `CLAUDE.md`).
Known issues and audit status: `docs/NOTES.md`. Session state: `docs/PROGRESS.md`.

## Project

Local SOCKS5 client (Python 3.12, stdlib only, target OS: Windows), a
Cloudflare Worker and a browser userscript. All three share one token and
one Worker interface.

- SOCKS5 on `127.0.0.1:1080`. Only DNS ATYP `*.googlevideo.com`:443 goes
  direct first and switches to the Worker on timeout/reset before the first
  reply (`handle_gv`). All other TCP goes to the Worker only, with no direct
  fallback (`select_socks_route`).
- PAC (`127.0.0.1:8089`) sends only googlevideo to SOCKS5. It is optional:
  `--pac-port 0` disables PAC only, never the routing.
- Optional loopback HTTP CONNECT bridge (`--http-connect-port`, off by
  default) forwards to the local SOCKS5. Routing stays in `handle_socks`.

## Project map

Read this first. Open only the files the task needs.

| Path | Role |
|---|---|
| `youtube-ws-proxy.py` | Launcher (`from ytws_client import *`) |
| `ytws_client/cli.py` | Args, TOML config, `build_cfg`, PAC server, `amain` |
| `ytws_client/config.py` | `Cfg`, `ConfigurationError`, `validate_worker_url` |
| `ytws_client/routing.py` | Pure: `matches_googlevideo`, `select_socks_route`, `make_pac` |
| `ytws_client/proxy.py` | SOCKS5 parsing, `handle_socks`, `handle_gv`, `race_direct`, `via_worker`, `run_pair`, pumps |
| `ytws_client/decisions.py` | `Decisions`: manual > force-file > TTL cache |
| `ytws_client/worker_ws.py` | RFC 6455 client |
| `ytws_client/runtime.py` | `STATS`, `NODES`, `log`, `EventLog`, `emit` |
| `ytws_client/dashboard.py` | Table, keys (`normalize_key`, `read_key`), ping |
| `ytws_client/diagnostics.py` | `--check`, `worker_health` |
| `ytws_client/http_connect.py`, `http_connect_bridge.py` | CONNECT parsing, loopback validation, listener, relay |
| `ytws_client/console_fit.py` | Pure: `clip_line`, `wrap_line` (ANSI-aware fit to console width) |
| `ytws_client/setup_help.py` | First-run hint: README pointer, `generate_tokens` |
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
node --check gv-cf.user.js
python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token TEST_TOKEN --check --host redirector.googlevideo.com
```

- `--check` needs the network. Without access to `workers.dev` it fails in
  `/diag`: that is not a code bug.
- `--help` only proves that the CLI imports. It does not replace compile and tests.
- No linter, formatter or type checker is configured. Do not add one.

## Code rules

- One module, one responsibility: put new logic in the module that owns it,
  or in a new module.
- Minimal diff: no unrelated renames, reformatting or splitting of existing
  code (`proxy.py`, `handle_gv`). New functions: 50 lines or fewer; new
  files: 300 or fewer.
- No new dependencies, abstractions or infrastructure files without asking.
  Reuse `run_pair`, `pump_*`, `direct_connect`, `try_open_ws`, `open_ws`,
  `reply_ok`, `Decisions`.
- Style: 4 spaces (Python), 2 spaces (JS), neutral English names. Do not
  extend the dense style (semicolons, one-line `if`) of `cli.py`, `proxy.py`,
  `dashboard.py`.
- Language: code, comments and agent docs in English; comments explain why,
  not what. Translate an old Russian comment only when you touch its line.
  User-facing text (log messages, CLI help, table, README) stays Russian.
- No stray `print` or debug dumps. With the dashboard on, write only via `log()`.
- Do not swallow exceptions in network paths. `run_pair` logs unexpected
  errors; ordinary disconnects only with `-v`. `EventLog.event` is the one
  intentional exception.
- Dashboard keys are read with `msvcrt.getwch`; a new key binding must be a Latin letter and, if it should work on
  Cyrillic layouts, get an entry in `LAYOUT_KEYS`. New dashboard lines must fit `width` (see `console_fit`).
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
- `via_worker` must send `first` to the Worker. If the replay buffer exceeds
  `REPLAY_MAX`, do not switch; drop the connection.
- Close everything opened before `SOCKS_OK` (`ws`, `rw`) via `reply_ok`.
- Change `STATS["active"]` and `nd["active"]` in `try/finally`; remove `cx`
  from `nd["cx"]` in `finally`.
- Wrap `transport.abort()` / `close()` in `try/except` (double close).
- `run_pair`: directions finish independently, EOF via `write_eof()`. No
  timeout on the first direction to complete; `drain_timeout` bounds only the
  drain of its peer afterwards. Never cancel while both directions are still
  running. Do not return to immediate cancel.

Security
- Worker URL is HTTPS only; TLS verification stays on. The client forwards
  encrypted bytes only and never replaces or decrypts certificates.
- `--listen` accepts loopback only. HTTP CONNECT bind validation accepts
  IPv4-mapped loopback (`::ffff:127.0.0.0/104`) and rejects every non-loopback bind.
- Worker: every route except `/` passes `gate()`. `/ws` accepts valid DNS names
  and connects only to validated public A/AAAA results; literal IPs require a
  non-empty `TCP_IP_CIDRS` (empty = all IPs denied; deny ranges always win).
  No `101` before `socket.opened` succeeds. `/gv/` query is not re-encoded;
  client cookies are never forwarded.
- Worker deny-list parsing fails loudly on invalid entries. IPv4-mapped IPv6
  is also checked through the IPv4 rules; 6to4, Teredo and other transition
  ranges are denied explicitly.
- Userscript: no `innerHTML` (Trusted Types); `localStorage` keys `gvcf.v1`,
  `gvcf.mode` need a migration before renaming; `WORKER`/`TOKEN` stay
  placeholders. With `@grant none` page scripts can read `window.gvCf`: never
  export `CFG` or `TOKEN`, only non-secret state.

## Tests

- Standard `unittest`, files `tests/test_*.py`. Deterministic: no live Worker,
  no real tokens, no public services. Network paths use local fakes
  (see `tests/test_half_close.py`).
- Bug fix: add a regression test that uses the real class, not a stub.
- New routing, protocol or security logic: add unit tests, including negative cases.
- Assert observable behavior, not only that code runs.
- Worker and userscript have no automated tests yet. Do not claim they are covered.

## Before finishing

1. Run compile, `--help`, the full test suite and `node --check` for each
   touched JS file. Report the real counts.
2. Re-read your diff: leftover debug, double close, leaked counters, a
   fallback that ignores manual mode, IPv4/IPv6.
3. Check the result against the task. Update `README.md` for any change in
   keys, CLI parameters or Worker routes.
4. State what was not verified: browser (PAC or SOCKS5, QUIC off), live
   Worker, Windows console (`msvcrt`). `node --check` proves syntax only.

Long tasks: keep `docs/PROGRESS.md` (done, verified, next, decisions, open
questions), update it after each milestone, and if the context is getting
full, save state there and stop.

## Boundaries

Ask first:
- changing the `/ws` protocol or query parameters;
- the domain filter or the port 443 rule;
- Worker allowlists, TLS behavior, new dependencies, deleting files;
- anything that widens domain or network permissions.

Never:
- put a real token in files, commands, logs, tests or comments; if one leaks,
  replace it and restart with a new one;
- publish `youtube-ws-proxy.toml`, `gv-bad.txt` or `*.log`, remove them from
  `.gitignore`, or paste `gv-bad.txt` into docs;
- allow an HTTP Worker URL, disable certificate checks or bind `--listen`
  to a non-loopback address.
