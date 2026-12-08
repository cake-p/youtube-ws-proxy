# NOTES
Known issues, legacy and audit status. Keep entries short. If the repository is
public, do not include exploit-level detail here.

Audit run on 2026-12-08. No application code changed during this audit.

## Open findings
1. **P0 — manual Google Video routes fixed.** `Decisions.__init__`
   (`ytws_client/decisions.py`) initializes `manual` as a set, while `set()` and
   `set_auto()` previously used it as a dict. It now initializes `manual` as
   `{}` and has a real-class regression test for direct, Worker and automatic
   route choices.
2. **Userscript token exposure.** `window.gvCf.cfg` exposes the whole `CFG`,
   including `TOKEN`. The token is also included in Worker query parameters.
   Treat the userscript token as visible to page scripts and avoid reusing a
   credential whose exposure would grant broader access.
3. **Userscript XHR has no route fallback or outcome accounting.** It registers
   `loadend` only; network `error`, `timeout` and `abort` are not distinguished,
   and a stalled direct XHR is not replayed through the Worker. (`gv-cf.user.js`)
4. **Userscript fetch wrapper's fallback is ineffective.** A synchronous
   `try/catch` surrounds the call to async `gvFetch`; errors become rejected
   promises and bypass that catch. (`gv-cf.user.js`)
5. **Worker TCP relay has no explicit backpressure** when forwarding `socket`
   reads with `server.send`; a slow WebSocket consumer may accumulate queued
   data. Worker token comparison uses ordinary string equality, and the token is
   accepted in the URL query. (`yt-proxy-worker.js`)
6. **`/diag` HTTP handling is intentionally minimal, but brittle.**
   `diagnostics.http_get` reads the response body without decoding chunked
   transfer encoding; callers detect status by substring and parse JSON with a
   greedy regex. Malformed or differently framed responses can be misread.
7. **Worker-open errors can be blank in console output.** `try_open_ws` logs the
   exception with `%s`; `TimeoutError.__str__()` is empty. Use `err_text(error)`
   in the console message as well as the event field.
8. **Diagnostic advice references a missing curl check.** `diagnostics.run_check`
   tells users to see the curl check, but README has no such instruction. Remove
   the claim or add the documented procedure.
9. **Node stats are never pruned.** `runtime.NODES` retains hosts for the
   process lifetime. Dashboard ping timing includes DNS resolution because it
   measures `open_connection(host, 443)` end-to-end.
10. **Coverage gaps:** no automated Worker/userscript tests; no direct tests for
    SOCKS `--listen` default/rejection, `/diag` parsing, or stale-node cleanup.
    The Worker and userscript checks below are syntax-only, not runtime tests.

## Latest verification
- `python -m compileall -q ytws_client`, `python -m py_compile youtube-ws-proxy.py`,
  `node --check yt-proxy-worker.js`, `node --check gv-cf.user.js`: passed.
- `PYTHONUTF8=1 python -m unittest discover -s tests -p "test_*.py"`: passed,
  120 tests. Configuration tests cover TOML loading and malformed TOML reporting.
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
