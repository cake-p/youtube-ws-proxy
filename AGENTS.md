# AGENTS.md

Rules for AI agents and developers. Claude Code loads this file through `CLAUDE.md`.

## Session start

1. If `HANDOFF.md` exists, read it and continue that task; delete it when the task is done.
2. Read `docs/ARCHITECTURE.md` (code map and Worker interface). Update it in the same change whenever files,
   modules or public functions move.
3. Read `docs/TECH_NOTES.md` before touching what it lists; do not fix its items as a side effect.
4. Reply to the user in Russian.

## Project

Local SOCKS5 client (Python 3.12, stdlib only, target OS: Windows), a Cloudflare Worker and a browser userscript
sharing one Worker interface. The client uses `TOKEN`; the userscript uses the scoped `GV_TOKEN` (`/gv/` and
`/diag` only), because page scripts can read it.

- SOCKS5 on `127.0.0.1:1080`. Only DNS ATYP `*.googlevideo.com`:443 goes direct first and switches to the Worker
  on timeout/reset before the first reply (`handle_gv`). All other TCP is Worker-only, no direct fallback
  (`select_socks_route`).
- PAC (`127.0.0.1:8089`) sends only googlevideo to SOCKS5; `--pac-port 0` disables PAC only, never routing.
- Optional loopback HTTP CONNECT bridge (`--http-connect-port`, off by default) forwards to the local SOCKS5;
  routing stays in `handle_socks`.

## Code map

`docs/ARCHITECTURE.md` holds the module map, flows, the Worker interface table and the test map. Open only the
files the task needs.

A change to Worker routes, query parameters (`dst`, `ip`, `port`, `k`, `__k`) or the `/diag` response in one
component requires checking the other two.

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

- `--check` needs the network; without access to `workers.dev` it fails in `/diag` (not a code bug).
- `--help` only proves that the CLI imports and does not replace compile and tests; `node --check` proves syntax only.
- No linter, formatter, type checker or build step is configured (TODO: owner to choose a linter). Do not add one
  without asking.

## Code rules

- Descriptive, neutral English names, consistent style, comments that explain why. One responsibility per module, class and
  function: put new logic in the module that owns it or in a new one, loosely coupled, so a feature needs minimal
  edits to existing code.
- No speculative abstractions, new dependencies or infrastructure files without asking. Reuse `run_pair`,
  `pump_*`, `direct_connect`, `try_open_ws`, `open_ws`, `reply_ok`, `Decisions`.
- Minimal diff: no unrelated renames, reformatting or splitting (`proxy.py`, `handle_gv`). New functions: 50 lines
  or fewer; new files: 300 or fewer.
- Style: 4 spaces (Python), 2 spaces (JS). Do not extend the dense style (semicolons, one-line `if`) of `cli.py`,
  `proxy.py`, `dashboard.py`.
- Code comments and agent docs in English only; translate an old Russian comment only when you touch its line.
  User-facing text (log messages, CLI help, table, README) stays Russian.
- No stray `print` or debug dumps; with the dashboard on, write only via `log()`.
- Do not swallow exceptions in network paths. `run_pair` logs unexpected errors, ordinary disconnects only with
  `-v`. `EventLog.event` is the one intentional exception.
- A new dashboard key is a Latin letter (keys are read with `msvcrt.getwch`) with a `LAYOUT_KEYS` entry if it must
  work on Cyrillic layouts; new dashboard lines must fit `width` (see `console_fit`).
- A new CLI argument must also work from `youtube-ws-proxy.toml` (`-` -> `_` via `set_defaults`), be documented
  in `README.md` and covered by a test.

## Tests

- Standard `unittest`, `tests/test_*.py`. Deterministic: no live Worker, real tokens or public services; network
  paths use local fakes (see `tests/test_half_close.py`).
- Add or update tests for new logic, behavior changes and bug fixes. A bug fix gets a regression test on the real
  class, not a stub. Routing, protocol and security logic also needs negative cases.
- A test that calls `handle_gv` or `rt.node()` registers hosts in `rt.NODES`; restore it (see
  `tests/test_replay_overflow.py`), because dashboard tests render from that table.
- Worker and userscript have no automated tests yet. Do not claim they are covered.

## Invariants (do not break)

Routing
- Everything outside DNS ATYP + port 443 + googlevideo is Worker-only: no `Decisions`, no `gv-bad.txt`, no direct
  connect, SOCKS reply `4` on failure.
- googlevideo priority: manual `D`/`W` > force-file > TTL cache > Direct First. Manual never switches path
  automatically: every fallback branch in `handle_gv` checks `cfg.dec.is_manual(host)`.
- A browser-side read error is not a node failure: no Worker switch, no `direct` mark. Mark `direct` only after a
  real reply (`cx["got"]`).

Tunnels
- `via_worker` sends `first` to the Worker. Past `REPLAY_MAX` do not replay: drop the connection. `handle_gv`
  counts a cut only for mode `stall` (the reply never came): it marks the node `worker` for the retry and counts
  `stalls` once. `replay_overflow` alone is not a cut; never test it after `race_direct`.
- Close everything opened before `SOCKS_OK` (`ws`, `rw`) via `reply_ok`. Change `STATS["active"]` and
  `nd["active"]` in `try/finally`; remove `cx` from `nd["cx"]` in `finally`. Wrap `transport.abort()` and
  `close()` in `try/except`.
- `run_pair`: directions finish independently, EOF via `write_eof()`. No timeout on the first direction to finish;
  `drain_timeout` bounds only the peer's drain; never cancel while both run (no return to immediate cancel).
  `race_direct` bounds its drain with `DRAIN_TIMEOUT` the same way.

Client
- SOCKS5 handshake reads go through `read_handshake` (`SOCKS_HANDSHAKE_TIMEOUT`). `runtime.NODES` is bounded by
  `NODES_MAX` (`prune_nodes` drops only idle nodes). A bind failure or bad `--listen`/`--pac-port` is a
  `ConfigurationError`, never a traceback. Parse `/diag` with `status_code`, `decode_body`, `parse_diag`.
- Log privacy: the log file names googlevideo hosts only; other destinations only with `--log-conns`
  (`host_loggable`, used by `emit` and `SOCKS_ROUTE`). `emit` never resolves a non-googlevideo host locally (DNS
  leak). Events with a host go through `emit`, never straight to `elog.simple`.
- Worker URL is HTTPS only; TLS verification stays on. The client forwards encrypted bytes and never replaces or
  decrypts certificates.
- `--listen` accepts loopback only. HTTP CONNECT bind validation accepts IPv4-mapped loopback
  (`::ffff:127.0.0.0/104`) and rejects every non-loopback bind.

Worker
- Every route except `/` passes `gate()`. `/ws` accepts only `TOKEN`; `/gv/` and `/diag` accept `TOKEN` or
  `GV_TOKEN`. A `/gv/` redirect carries the caller's key, never `TOKEN`. Never give the userscript `TOKEN`.
- `TOKEN` and `GV_TOKEN` are at least `MIN_TOKEN_LENGTH` (32) characters; keep `TOKEN_LENGTH` in `setup_help.py`
  at or above it (a test reads the Worker constant). Compare only with `safeEqual`, never `===`. The token is in
  the URL query: never add request-URL logging to the Worker.
- `/ws` accepts valid DNS names and connects only to validated public A/AAAA results. Literal IPs need a
  non-empty `TCP_IP_CIDRS` (empty = all IPs denied; deny ranges always win). Ports: only `TCP_PORTS` (default
  `80,443`), checked right after the token for both `dst` and `ip`; port 25 stays blocked. Invalid `TCP_PORTS`,
  `TCP_IP_CIDRS`, `TCP_IDLE_SECONDS`, `GV_TOKEN` or deny entries fail loudly.
- Deny list: IPv4-mapped IPv6 is also checked through the IPv4 rules; 6to4, Teredo and other transition ranges
  are denied explicitly, plus `::/8`, `3fff::/20`, `fec0::/10`.
- Connect path: A and AAAA via `Promise.allSettled`; one invalid or denied record rejects the whole answer;
  `openTcp` tries at most `MAX_CONNECT_ATTEMPTS` validated addresses; no `101` before `socket.opened` succeeds.
  A tunnel closes after `TCP_IDLE_SECONDS` idle (default 600, `0` disables) or over `MAX_QUEUED_BYTES` queued
  (close 1011). Add no hard lifetime cap: it cuts transfers.
- Keep the three destination-name validators identical (`handle_socks`, `http_connect._DNS_LABEL_RE`, Worker
  `isValidDnsName`); `_` is rejected on purpose and a test pins it.
- `/gv/` query is not re-encoded; client cookies are never forwarded.

Userscript
- No `innerHTML` (Trusted Types). `localStorage` keys `gvcf.v1`, `gvcf.mode` need a migration before renaming.
  `WORKER`/`TOKEN` stay placeholders. With `@grant none` page scripts can read `window.gvCf` (its mutators are
  page-callable by design): never export `CFG` or `TOKEN`, only non-secret state.
- The Worker tags answers proxied from googlevideo with `x-gv-via: cf-worker` and exposes it
  (`access-control-expose-headers`). Only a Worker-own error (no tag) or a tagged `403` switches a node to
  direct; other tagged statuses pass through without touching decisions or counters. Keep the tag and its exposure when editing `handleGv`.
- The `window.fetch` wrapper handles async `gvFetch` failures with `.catch`: only a non-network, non-abort error
  of a replayable request falls back to the native fetch. An XHR with no response goes through `onStall(rq, true)`.
  `save()` merges decisions (later expiry wins); only `save(true)` replaces them. `gvCf.mode()` accepts `auto`,
  `worker`, `off` only.

## Before finishing

1. Run compile, `--help`, the full test suite and `node --check` for each touched JS file. Report real counts.
2. Review your diff against the task: bugs, edge cases (IPv4/IPv6), security, leftover debug, double close, leaked
   counters, a fallback that ignores manual mode.
3. Update `README.md` for changed keys, CLI parameters or Worker routes, and `docs/ARCHITECTURE.md` for structure.
4. State what was not verified: browser (PAC or SOCKS5, QUIC off), live Worker, Windows console (`msvcrt`).
5. Log out-of-scope improvements, legacy code and vulnerabilities in `docs/TECH_NOTES.md`. Report a critical
   vulnerability to the user immediately, not at the end.

On a context-limit warning, or if the next step may not fit in the remaining context, stop and write `HANDOFF.md`
in the repo root: goal, progress (done and verified), next steps, key decisions, open questions.

## CI/CD

- TODO: no CI exists. Create a pipeline (`.github/workflows/ci.yml`; the repo is on GitHub) that runs on every push
  and pull request: lint, tests, build. No linter or build step is configured, so until the owner chooses them,
  lint and build are the syntax and import checks from "Commands".
- Deploy only through the pipeline, after all checks pass (TODO: no deploy pipeline; the owner deploys the Worker
  by hand today). Agents never deploy by hand.
- Never bypass checks (`--no-verify`, skipped or deleted tests, weakened assertions).

## Boundaries

Ask first: changing the `/ws` protocol or query parameters; the domain filter or the port 443 rule; Worker
allowlists (including `TCP_PORTS` defaults and `MIN_TOKEN_LENGTH`), TLS behavior, new dependencies, deleting files;
anything that widens domain or network permissions.

Never:
- put a real token or other secret in files, commands, logs, tests, comments or commits; if one leaks, replace it
  and restart with a new one;
- publish `youtube-ws-proxy.toml`, `gv-bad.txt` or `*.log`, remove them from `.gitignore`, or paste `gv-bad.txt`
  into docs;
- allow an HTTP Worker URL, disable certificate checks or bind `--listen` to a non-loopback address.
