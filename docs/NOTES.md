# NOTES
Known issues, legacy and audit status. Keep entries short. If the repository is
public, do not include exploit-level detail here.

Audit updated on 2026-12-09.

## Resolved findings
- **Manual Google Video routes.** `Decisions.__init__`
   (`ytws_client/decisions.py`) initializes `manual` as `{}` and the real-class
   regression tests cover direct, Worker and automatic route choices.

- **Diagnostic curl check.** README documents a safe `/diag` request using
  `curl.exe` and a placeholder token.

## Open findings
1. **Userscript token exposure.** `window.gvCf.cfg` exposes the whole `CFG`,
   including `TOKEN`. The token is also included in Worker query parameters.
   Treat the userscript token as visible to page scripts and avoid reusing a
   credential whose exposure would grant broader access.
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
    The Worker and userscript checks below are syntax-only, not runtime tests.

## Latest verification
- Audit run on 2026-12-09. Documentation, local ignored configuration and
  Worker timeout logging checked.
- `python -m compileall -q ytws_client`, `python -m py_compile youtube-ws-proxy.py`,
  `node --check yt-proxy-worker.js`, `node --check gv-cf.user.js`: passed.
- `PYTHONUTF8=1 python -m unittest discover -s tests -p "test_*.py"`: passed,
  121 tests. The suite passes after restoring the default `http_connect_port = 0`
  and placeholder credentials in local ignored TOML configuration. Test config
  helpers use isolated empty TOML files and CLI overrides so a developer's local
  credentials or listener ports cannot change test expectations.
- Network tests use ephemeral loopback ports instead of fixed application defaults
  (`1080`, `8089`, `18080`), so an already-running local proxy should not block
  the suite.
- The Worker filename matches the repository and docs: `yt-proxy-worker.js`.
  The previous note claiming a filename mismatch was incorrect and is removed.
- Not verified: browser behavior (PAC/SOCKS5, QUIC off), live Worker (`--check`),
  userscript in a browser, Windows console key handling (`msvcrt`).

## Legacy and cleanup candidates
- `--domains` and `--no-fallback` remain compatibility options. `--domains`
  does not affect routing or PAC (`make_pac` ignores it); `cfg.fallback` is only
  logged.
- Apparently unused state: `nd["last_up"]`, `cx["last_down_t"]`, and
  `via_worker`'s `t_start` parameter. `Cfg` is an empty class; node/connection
  state uses string-key dicts; `render_dashboard` mutates module globals.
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
- Worker `DEFAULT_TCP_DOMAINS` is wider than the client's Google Video scope;
  the client limits itself. Do not widen either allowlist without an explicit
  request.
