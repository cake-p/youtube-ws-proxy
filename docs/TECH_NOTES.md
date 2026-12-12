# TECH NOTES

Out-of-scope improvements, legacy code, vulnerabilities and verification status. Keep entries short. The
repository may be public: no exploit-level detail. Log a new finding here instead of fixing it as a side effect;
report a critical vulnerability to the owner immediately.

Last updated: 2026-12-11. Replaces `docs/NOTES.md`, which now only points here.

## Vulnerabilities and security notes

No critical vulnerability is known. Severity is an assessment, not a measurement.

| ID | Severity | Status | Summary |
|---|---|---|---|
| S1 | medium | open, reduced | The userscript token is part of the request URL (`__k`), so page scripts on youtube.com can observe it (for example through resource timing). The userscript now uses the scoped `GV_TOKEN` (`/gv/` and `/diag` only; `/ws` rejects it), so a leak no longer grants the TCP relay. Residual: a leaked `GV_TOKEN` is still an open googlevideo relay, and a Worker without `GV_TOKEN` keeps the old behavior (the userscript then needs `TOKEN`). A full fix needs `GM_xmlhttpRequest` or header-based auth. |
| S2 | low | open | The `/ws` token travels in the URL query, so request-URL logging on the Worker (Workers Logs, Observability, Logpush) would record it. `README.md` warns about it. Header-based auth would change the `/ws` protocol: ask first. |
| S3 | low | accepted | Token guesses are not rate limited, on purpose: the Workers rate-limit binding counts calls per location, cannot tell a correct guess from valid traffic without counting both, and rejected requests still reach the Worker. The defense is entropy (at least 32 characters; generated tokens have 40). |
| S4 | medium | accepted | With a leaked `TOKEN`, `/ws` is a TCP relay to any public host on the allowed ports (`TCP_PORTS`, default `80,443`) after DNS and deny-list validation. This is the product's purpose; keep `TOKEN` out of page scripts and logs. |
| S5 | low | accepted | Page scripts can call the `gvCf` mutators (`mode`, `force`, `reset`). They cannot reach a secret. |
| S6 | unknown | unverified | Operational: running a Worker as a general TCP relay may conflict with Cloudflare's terms of service. Not checked. |

## Open findings

1. **Worker TCP relay has no send-side backpressure.** `server.send` in the socket read loop cannot be throttled:
   the Workers WebSocket API exposes no buffered amount. The receive side is capped (`MAX_QUEUED_BYTES`, 8 MiB),
   so an upload that outruns its destination is cut once 8 MiB is queued. (`yt-proxy-worker.js`)
2. **Browser half-close is not forwarded.** `pump_tcp_to_ws` returns on the browser's EOF without telling the
   Worker, and the Worker has no message for it. The tunnel closes when both directions are done, so TLS traffic is
   unaffected; a client that half-closes and waits for the answer is not supported. A direct connection whose
   client closes its write side before the first reply drops that reply (`race_direct` returns `ok`). Fixing either
   needs a `/ws` protocol message: ask first.
3. **Idle timeout is untested live.** `TCP_IDLE_SECONDS` relies on `setTimeout` firing while a WebSocket is open
   in the Workers runtime; the Node harness cannot confirm that. If the timer never fires, no idle tunnel is closed.
4. **Accepted by design.** No cap on simultaneous SOCKS5 connections (loopback only, stalled handshakes time out);
   destination names with `_` are rejected by all three validators (`tests/test_http_connect_bridge.py` pins it);
   a reset in one browser tab can be merged back by another tab's later save (decisions expire after 10 minutes);
   dashboard ping timing includes DNS resolution (it measures `open_connection(host, 443)`).
5. **No CI/CD.** There is no `.github/workflows`, linter, build step or deploy pipeline; the Worker is deployed by
   hand (`README.md`). `AGENTS.md` requires lint, tests and build on every push and pull request.
6. **Coverage gaps.** No automated Worker or userscript tests in the repository (the Node harnesses used for the
   audit fixes are not committed); dashboard and console key handling are not exercised on a real Windows console.

## Legacy and cleanup candidates

- `ytws_client/policy.py` and `ytws_client/websocket.py` are 4 to 5 line re-export shims that an earlier entry
  claimed were removed. `LegacyRemovalTests.test_compat_modules_and_aliases_are_gone` expects them gone and fails
  for both. Deleting files needs the owner's approval.
- `docs/PROGRESS.md` is a stale session file (superseded by `HANDOFF.md`, git-ignored). `docs/NOTES.md` is a
  pointer to this file. Both can be deleted.
- `Cfg` is an empty class; node and connection state use string-key dicts; `render_dashboard` mutates module globals.
- Worker `/ws` still defaults a missing `port` to 443 for old clients. Removing it changes the protocol: ask first.
- `proxy.py` is about 410 lines and `handle_gv` about 100. Possible splits: SOCKS parsing, tunnel pumps, Google
  Video handlers. Split only when requested.
- `cli.py`, `proxy.py` and `dashboard.py` use a dense style. Do not extend it or reformat it wholesale.

## Behavior notes (do not change without checking the routing invariants)

- `race_direct` returns `stall` only on replay-buffer overflow. The code aborts that client connection rather than
  replaying more than `REPLAY_MAX`, marks the node `worker`, and leaves the retry to the browser or application.
  `note_cut` may therefore report 0 KB received. A connection that overflowed the buffer but still got a reply is
  healthy (mode `ok`); `handle_gv` must not read `replay_overflow` directly.
- Worker `/ws` accepts valid DNS names by default and checks all A/AAAA results before connecting; the client still
  limits its own routing. Literal IPs require `TCP_IP_CIDRS`.
- `race_direct` and `run_pair` use the same drain bound after the first direction ends; keep them in step.

## Resolved findings

Security and protocol
- **Worker DNS validation.** Outbound `SocketInfo.remoteAddress` is the input `host:port`, not the resolved peer IP.
  `/ws` now resolves A/AAAA over Cloudflare DNS-over-HTTPS, rejects every private or reserved result and connects to
  a validated literal IP, preventing both the false 502 and DNS rebinding between check and connect.
- **Worker deny list.** The `::ffff:0:0/96` entry never parsed and matched nothing, so IPv4-mapped addresses were
  not denied. The entry is fixed, mapped addresses are also checked through the IPv4 rules, NAT64 (`64:ff9b::/96`)
  and 6to4 (`2002::/16`) are denied, and an unparsable entry fails loudly at load. Later: `::/8`, `3fff::/20` and
  `fec0::/10` are denied too.
- **Shared token for the userscript and the TCP relay.** `/ws` accepts only `TOKEN`; the optional `GV_TOKEN` opens
  only `/gv/` and `/diag`. The `/gv/` redirect returns the key the caller presented, not `TOKEN`. An invalid
  `GV_TOKEN` (shorter than 32 characters or equal to `TOKEN`) fails loudly at load.
- **Weak Worker token and unrestricted ports.** The minimum was 8 characters with an ordinary `===` comparison and
  `/ws` accepted any port except 25. Now `MIN_TOKEN_LENGTH = 32` (generated tokens have 40), tokens are compared
  with `safeEqual` (best effort), and `/ws` accepts only `TCP_PORTS`, checked after the token. A Python test checks
  that the generated length meets the Worker minimum.
- **Destinations in the log file and local DNS lookups for them.** `SOCKS_ROUTE` was written for every connection
  (a browsing history in `youtube-ws-proxy.log`), and `emit` resolved any host without a peer IP through the local
  resolver, so a `WORKER_REJECTED` (or `CONN` with `--log-conns`) for a Worker-only destination sent its name to the
  ISP's DNS. Now the file names googlevideo hosts only unless `--log-conns` is set, and only googlevideo hosts are
  resolved locally. `tests/test_log_privacy.py` covers it (three of its seven tests fail on the old code). Console
  messages still show other hostnames and are not persisted by the client.
- **Userscript console exposure.** `window.gvCf.cfg` exports only `MODE` and whether `WORKER` is configured; it no
  longer exposes `CFG` or `TOKEN`.

Correctness
- **Manual Google Video routes.** `Decisions.__init__` initializes `manual` as `{}`; real-class regression tests
  cover direct, Worker and automatic route choices.
- **`run_pair` cut live tunnels.** Both pumps were cancelled after `2 * drain_timeout` (about 60 s) even while
  active, which also affected the HTTP CONNECT bridge. The first wait has no timeout now; `drain_timeout` applies
  only to the peer's drain. Regression test: `test_active_tunnel_outlives_drain_timeout`.
- **Healthy direct connection reported as cut.** `handle_gv` tested the `replay_overflow` flag instead of mode
  `stall`: a client that sent more than `REPLAY_MAX` before the reply, and then got one, was logged as a cut,
  counted twice in `stalls`, not recorded as `direct` and aborted at the end. The same branch ran first for a real
  stall and skipped marking the node `worker`. Fixed; `tests/test_replay_overflow.py` covers the healthy, stall and
  manual cases with real loopback sockets (two of its three tests fail on the old code).
- **Any Worker 4xx/5xx treated as a Worker failure.** The userscript switched a node to direct on every error
  status, including googlevideo's own 404/416/5xx passed through the Worker. Now only Worker-own errors (no
  `x-gv-via` tag) and a tagged 403 (IP-bound link) switch the node; the Worker exposes the tag to the page. A
  Worker older than 2.4 does not expose it and keeps the old behavior.
- **Loopback check on Python 3.12.** `is_loopback_bind` accepts IPv4-mapped loopback (`::ffff:127.0.0.1`), which
  `ipaddress` only treats as loopback on 3.13+.
- **Medium and minor audit remarks.** Client: dead `forced` branch in `handle_gv` removed; SOCKS5 handshake reads
  time out (`SOCKS_HANDSHAKE_TIMEOUT`, 15 s); `race_direct` waits `DRAIN_TIMEOUT` instead of a hard-coded 2 s after
  the browser's EOF; `--listen host:abc` and a busy SOCKS5 or PAC port are `ConfigurationError`s; `runtime.NODES` is
  bounded (`NODES_MAX`); `/diag` is parsed by status code, de-chunked body and `json.loads`. Worker: A and AAAA
  lookups are independent (`allSettled`), up to three validated addresses are tried, queued client bytes are capped
  (8 MiB), idle tunnels close after `TCP_IDLE_SECONDS`, and the CORS defaults cover every origin the userscript runs
  on. Userscript: the fetch wrapper falls back to the native fetch on an internal failure (the old synchronous
  `try/catch` around async `gvFetch` never ran), an XHR with no response is learned for the next request,
  decisions are merged between tabs, and `gvCf.mode()` validates its argument. Python tests:
  `tests/test_client_robustness.py` (all 13 of its tests fail on the old code).

Cleanup and usability
- **Legacy code removed.** `--domains`, `--no-fallback` (`cfg.domains`, `cfg.fallback`, `make_pac`'s ignored
  `domains` argument, `runtime.DOMAINS`), the `LegacyWebSocket`/`legacy_mask`/`matches` aliases, unused
  `nd["last_up"]`, `cx["last_down_t"]` and `via_worker`'s `t_start`. The shims `policy.py` and `websocket.py` were
  meant to go too but are still in the tree (see "Legacy and cleanup candidates").
- **Python 3.8-era leftovers removed.** The target is Python 3.12: `asyncio.TimeoutError` became `TimeoutError`,
  `asyncio.ensure_future` on coroutines became `asyncio.create_task`, the unused `_bg` helper and the `coding:` line
  in the launcher are gone. The IPv4-mapped loopback check in `http_connect.py` is intentionally kept.
- **Dashboard keys on non-English layouts.** Keys are read with `msvcrt.getwch` and Cyrillic `в ц ф з` map to
  `d w a p` (`LAYOUT_KEYS`). Other non-Latin layouts are not covered.
- **Console overflow.** `render_dashboard(width=...)` wraps info lines at ` | ` and clips table and event rows
  (`console_fit.py`). Height overflow (more rows than the window) is not handled.
- **First run.** A missing `--worker` or `--token` raises `ConfigurationError` with a README pointer and two
  generated example tokens (`setup_help.py`).
- **Diagnostic curl check.** `README.md` documents a safe `/diag` request using `curl.exe` and a placeholder token.

## Latest verification (2026-12-11)

- `python -m compileall -q ytws_client`, `python -m py_compile youtube-ws-proxy.py`,
  `python youtube-ws-proxy.py --help`, `node --check yt-proxy-worker.js`, `node --check gv-cf.user.js`: passed.
- `PYTHONUTF8=1 python -m unittest discover -s tests -p "test_*.py"`: 173 tests (Python 3.12), 171 pass. The two
  failures are `LegacyRemovalTests.test_compat_modules_and_aliases_are_gone` for `ytws_client.policy` and
  `ytws_client.websocket` (files still present).
- Local Node harnesses with mocked sockets, DNS-over-HTTPS, `WebSocketPair`, `fetch` and XHR (not committed): 115
  checks for the Worker and 66 for the userscript, all passing; the new Worker and userscript checks fail on the
  files from before the fixes. These mocks do not replace a live Cloudflare Worker or a browser.
- Test hygiene: config helpers use isolated empty TOML files and CLI overrides, so a developer's local credentials or
  listener ports cannot change expectations; network tests use ephemeral loopback ports.
- Not verified: live Cloudflare Worker (DNS-over-HTTPS in Workers, idle timer), browser behavior (PAC or SOCKS5,
  QUIC off), the userscript in a browser, Windows console key handling (`msvcrt`) and wrapping in a real console.
