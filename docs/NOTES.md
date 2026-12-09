# NOTES
Known issues, legacy and audit status. Keep entries short. If the repository is
public, do not include exploit-level detail here.

Audit updated on 2026-12-09 (fixes applied: see Resolved findings).

## Resolved findings
- **Worker DNS validation.** Outbound `SocketInfo.remoteAddress` is the input
  `host:port`, not the resolved peer IP. `/ws` now resolves A/AAAA over Cloudflare
  DNS-over-HTTPS, rejects every private/reserved result and connects to a validated
  literal IP, preventing both the false 502 and DNS rebinding between check/connect.
- **Manual Google Video routes.** `Decisions.__init__`
   (`ytws_client/decisions.py`) initializes `manual` as `{}` and the real-class
   regression tests cover direct, Worker and automatic route choices.

- **Diagnostic curl check.** README documents a safe `/diag` request using
  `curl.exe` and a placeholder token.
- **Userscript console exposure.** `window.gvCf.cfg` exports only `MODE` and
  whether `WORKER` is configured; it no longer exposes `CFG` or `TOKEN`.
- **`run_pair` cut live tunnels.** Both pumps were cancelled after
  `2 * drain_timeout` (~60 s) even while active, which also affected the HTTP
  CONNECT bridge. The first wait now has no timeout; `drain_timeout` applies only
  to the peer's drain. Regression test: `test_active_tunnel_outlives_drain_timeout`.
- **Worker deny list.** The `::ffff:0:0/96` entry never parsed and matched nothing,
  so IPv4-mapped addresses were not denied. The entry is fixed, mapped addresses
  are also checked through the IPv4 rules, NAT64 (`64:ff9b::/96`) and 6to4
  (`2002::/16`) are denied, and an unparsable entry now fails loudly at load.
- **Userscript console API.** `window.gvCf.cfg` no longer exports `CFG`/`TOKEN`.
- **Loopback check on Python 3.12.** `is_loopback_bind` now accepts IPv4-mapped
  loopback (`::ffff:127.0.0.1`), which `ipaddress` only treats as loopback on 3.13+.

- **Legacy code removed.** `--domains`, `--no-fallback` (`cfg.domains`, `cfg.fallback`,
  `make_pac`'s ignored `domains` argument, `runtime.DOMAINS`), `policy.py`, `websocket.py`
  and the `LegacyWebSocket`/`legacy_mask`/`matches` aliases, unused `nd["last_up"]`,
  `cx["last_down_t"]`, `via_worker`'s `t_start`.
- **Python 3.8-era leftovers removed.** The target is Python 3.12: `asyncio.TimeoutError` (an alias of
  `TimeoutError` since 3.11) became `TimeoutError`, `asyncio.ensure_future` on coroutines became
  `asyncio.create_task`, the unused `_bg` helper and the `coding:` line in the launcher are gone.
  The IPv4-mapped loopback check in `http_connect.py` is intentionally kept (needed on 3.12).
- **Dashboard keys on non-English layouts.** Keys are read with `msvcrt.getwch` and
  Cyrillic `в ц ф з` map to `d w a p` (`LAYOUT_KEYS`). Other non-Latin layouts are not covered.
- **Console overflow.** `render_dashboard(width=...)` wraps info lines at ` | ` and clips
  table/event rows (`console_fit.py`). Height overflow (more rows than the window) is not handled.
- **First run.** A missing `--worker`/`--token` raises `ConfigurationError` with a README pointer
  and two generated example tokens (`setup_help.py`).

## Open findings
1. **Userscript token exposure.** The token is part of the Worker request URL
   (`__k`), so page scripts on youtube.com can still observe it (for example
   through resource timing). Treat the userscript token as visible to page
   scripts and avoid reusing a credential whose exposure would grant broader
   access. Fully fixing this needs `GM_xmlhttpRequest` or header-based auth.
2. **Userscript XHR has no route fallback or outcome accounting.** It registers
   `loadend` only; network `error`, `timeout` and `abort` are not distinguished,
   and a stalled direct XHR is not replayed through the Worker. (`gv-cf.user.js`)
3. **Userscript fetch wrapper's fallback is ineffective.** A synchronous
   `try/catch` surrounds the call to async `gvFetch`; errors become rejected
   promises and bypass that catch. (`gv-cf.user.js`)
4. **Worker TCP relay has no explicit backpressure** when forwarding `socket`
   reads with `server.send`; a slow WebSocket consumer may accumulate queued
   data. Worker token comparison uses ordinary string equality, and the token is
   accepted in the URL query. (`yt-proxy-worker.js`)
5. **`/diag` HTTP handling is intentionally minimal, but brittle.**
   `diagnostics.http_get` reads the response body without decoding chunked
   transfer encoding; callers detect status by substring and parse JSON with a
   greedy regex. Malformed or differently framed responses can be misread.
6. **Node stats are never pruned.** `runtime.NODES` retains hosts for the
   process lifetime. Dashboard ping timing includes DNS resolution because it
   measures `open_connection(host, 443)` end-to-end.
7. **Coverage gaps:** no automated Worker/userscript tests; no direct tests for
    SOCKS `--listen` default/rejection, `/diag` parsing, or stale-node cleanup.
    The Worker and userscript checks below are syntax-only, not runtime tests;
    the Worker deny list was only checked by hand in Node, without a test file.

## Latest verification
- Audit run on 2026-12-09. Documentation, local ignored configuration and
  Worker timeout logging checked.
- `python -m compileall -q ytws_client`, `python -m py_compile youtube-ws-proxy.py`,
  `node --check yt-proxy-worker.js`, `node --check gv-cf.user.js`: passed.
- `PYTHONUTF8=1 python -m unittest discover -s tests -p "test_*.py"`: passed,
  149 tests (Python 3.12). Worker DNS resolver and `/ws` route also passed local mocked Node
  smoke tests (A/AAAA parsing, allowlist, private-IP rejection, pinned-IP connect).
  These mocks do not replace a live Cloudflare Worker test. The suite passes after
  restoring the default `http_connect_port = 0`
  and placeholder credentials in local ignored TOML configuration. Test config
  helpers use isolated empty TOML files and CLI overrides so a developer's local
  credentials or listener ports cannot change test expectations.
- Network tests use ephemeral loopback ports instead of fixed application defaults
  (`1080`, `8089`, `18080`), so an already-running local proxy should not block
  the suite.
- The Worker filename matches the repository and docs: `yt-proxy-worker.js`.
  The previous note claiming a filename mismatch was incorrect and is removed.
- Not verified: live Cloudflare Worker deployment / DNS-over-HTTPS behavior in
  Workers, browser behavior (PAC/SOCKS5, QUIC off), userscript in a browser,
  Windows console key handling (`msvcrt`) and
  wrapping in a real console window.

## Legacy and cleanup candidates
- `Cfg` is an empty class; node/connection state uses string-key dicts;
  `render_dashboard` mutates module globals.
- Worker `/ws` still defaults a missing `port` to 443 for old clients. Removing
  it changes the `/ws` protocol: ask first.
- `proxy.py` is about 400 lines and `handle_gv` about 100. Possible future
  splits: SOCKS parsing, tunnel pumps, Google Video handlers. Only split when
  requested.
- `cli.py`, `proxy.py` and `dashboard.py` use dense style. Do not extend it or
  reformat wholesale as a side effect.

## Behavior notes — do not change without checking routing invariants
- `race_direct` returns `stall` only on replay-buffer overflow. The current
  code aborts that client connection rather than replaying more than
  `REPLAY_MAX`; automatic retry is up to the calling browser/application.
  `note_cut` may consequently report 0 KB received.
- Worker `/ws` accepts valid DNS names by default and checks all A/AAAA results
  before connecting; the client still limits its own routing. Literal IPs
  require `TCP_IP_CIDRS`.
