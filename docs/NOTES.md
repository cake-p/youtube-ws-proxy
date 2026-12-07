# NOTES

Known issues, legacy and audit status. Short entries only. If the repository
is public, keep exploit-level detail out of this file.
Statuses come from code review on 2026-12-07 unless marked "run".

## P0: found, not fixed

1. `Decisions.manual` is created as `set()` in `decisions.py` but used as a
   dict (`self.manual[host]`, `self.manual.pop(host, None)`). Result (run):
   `set(..., manual=True)` raises `TypeError`, `get()` raises `TypeError` for a
   host in `manual`, `set_auto()` raises `TypeError`. Manual `D`/`W`/`A` in the
   dashboard is broken. Fix: `self.manual = {}`. Add a regression test with the
   real `Decisions` class: existing tests use a stub, so they miss this.

## Audit status

Source plan: `yt-ws-client-code-audit-remediation-instructions.md` (its status
block is outdated; update it after confirming the items below).

| Item | Status |
|---|---|
| 1.3 HTTPS-only Worker URL | Done, tests in `tests/test_worker_url.py` |
| 2.4 TCP half-close | Done, tests in `tests/test_half_close.py` |
| 1.1 Non-loopback `--listen` | Implemented in `build_cfg` (always rejected, no opt-in). No test for default bind or rejection |
| 2.1 Wait for `socket.opened` before `101` | Implemented in the Worker (10 s timeout). No JS test |
| 1.2 Token exposure in userscript | Open: `window.gvCf.cfg` returns `TOKEN`; token is in every Worker URL query |
| 2.2 XHR `error`/`timeout`/`abort` | Open: only `loadend` is handled, outcome is not recorded |
| 2.3 `gvFetch` fallback | Open: sync `try/catch` around an async function never fires, so the fallback to `origFetch` is unreachable |
| Section 3 | Open (backpressure, `NODES` pruning, framing, constant-time compare, lifecycle) |

## Open findings, by risk

1. `/diag` parsing (`worker_health`, `run_check`): status is found by the
   substring `" 200"`, JSON by regex `\{.*\}`, `http_get` does not decode chunked.
2. Worker: token in the query string (can reach logs); non-constant-time
   compare; no backpressure on `server.send`; odd name `v_origins`.
3. `try_open_ws` logs `error` with `%s`; `TimeoutError` prints empty. Use `err_text(error)`.
4. `run_check` points to a "curl check from the instructions" that does not
   exist in README: remove the line or write the instruction.
5. Hypothesis, not checked: `WebSocket.recv` calls `drain()` (pong) while
   `send()` may call `drain()` too.
6. `NODES` is never pruned; ping includes DNS time.
7. No automated tests for the Worker and userscript (audit section 4), nor for
   SOCKS5 bind defaults, `/diag` parsing or stale-node cleanup.

## Legacy and cleanup candidates

- `--domains` and `--no-fallback` are kept for compatibility. `--domains` does
  not affect routing or PAC (`make_pac` ignores its list); `cfg.fallback` is
  only logged.
- Dead fields: `nd["last_up"]`, `cx["last_down_t"]`, parameter `t_start` of
  `via_worker`. `class Cfg: pass` and string-key dicts `nd`/`cx` instead of
  small classes. `render_dashboard` mutates module globals.
- `proxy.py` is about 400 lines and `handle_gv` about 100. Split candidates:
  SOCKS5 parsing, tunnel pumps, googlevideo handlers. Only when asked.
- `cli.py`, `proxy.py`, `dashboard.py` use dense style (semicolons, one-line
  `if`). Do not extend it; do not reformat wholesale.

## Do not change unasked

- `race_direct` returns `stall` only on replay-buffer overflow
  (`cx["replay_overflow"]`): the connection is dropped and the browser retries
  through the Worker. `note_cut` then prints "received 0 KB".
- Worker `DEFAULT_TCP_DOMAINS` is wider than the client's googlevideo scope;
  the client limits itself. Do not widen it either.

## Never verified in this environment

Browser (PAC or SOCKS5, QUIC off), real Worker (`--check`), Windows console
keys (`msvcrt`), `node --check`, userscript in a browser.
