# HANDOFF

Written 2026-12-11. Delete this file when the task below is done.

## Goal

Finish hardening `youtube-ws-proxy` after the code audit, bring the agent docs to the current standard
(`AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/TECH_NOTES.md`, this file), then set up CI.

## Progress (done and verified)

- Audit fixes applied, each with a regression test or a Node harness check: scoped `GV_TOKEN`; token length 32,
  `safeEqual` and `TCP_PORTS`; the `replay_overflow` cut bug; `x-gv-via` error classification in the userscript; log
  privacy and no local DNS for other hosts; the medium and minor remarks (handshake timeout, drain bound, config
  errors, `NODES` bound, `/diag` parsing, Worker DNS fallback, deny ranges, queue cap, idle timeout, CORS defaults,
  userscript fallback, XHR learning, multi-tab merge). Details: `docs/TECH_NOTES.md`, "Resolved findings".
- Docs: `AGENTS.md` rewritten; `docs/ARCHITECTURE.md` and `docs/TECH_NOTES.md` created; `docs/NOTES.md` is now a
  pointer; `CLAUDE.md` trimmed; `.gitignore` un-ignores the two new docs.
- Verified on 2026-12-11: compile, `--help`, `node --check` for both JS files; 173 unit tests, 171 pass (the two
  failures are the legacy shims below); 115 Worker and 66 userscript checks in local Node harnesses (not committed).
- Not verified: live Cloudflare Worker (including the idle timer), the userscript in a browser, Windows console.

## Next steps

1. Owner decision: delete `ytws_client/policy.py` and `ytws_client/websocket.py` (nothing imports them; this makes
   the two failing tests pass). Ask first: deleting files.
2. Owner: deploy Worker 2.5; create the `GV_TOKEN` secret (32+ characters, different from `TOKEN`) and put it into
   the userscript `CFG.TOKEN`; replace any token shorter than 32 characters in the Worker and in the client; delete
   the old `youtube-ws-proxy.log`, which may hold a destination history from before the privacy fix.
3. CI/CD: create `.github/workflows/ci.yml` that runs on every push and pull request (compile, `--help`, unittest,
   `node --check`); owner chooses a linter and decides on a build and deploy pipeline (`AGENTS.md`, "CI/CD").
4. Delete the stale `docs/PROGRESS.md` and the pointer `docs/NOTES.md`.
5. Optional, ask first: commit the Node harnesses as tests (new infrastructure); a `/ws` protocol message for
   half-close (`docs/TECH_NOTES.md`, open finding 2).

## Key decisions

- Destination names with `_` stay rejected (`tests/test_http_connect_bridge.py` pins it). No cap on SOCKS5
  connections (loopback only, handshake timeout instead).
- Worker: idle timeout `TCP_IDLE_SECONDS` default 600, no hard lifetime cap; queued client bytes capped at 8 MiB
  (an upload faster than its destination is cut); no in-Worker rate limit (token entropy is the defense).
- The userscript never gets `TOKEN`; an XHR with no response is learned for the next request, not replayed.
- The log file names googlevideo hosts only unless `--log-conns`; only googlevideo hosts are resolved locally.
- CORS defaults were widened to `youtube.com`, `tv.` and `studio.youtube.com` (the userscript runs there).
- Docs layout: `AGENTS.md` keeps rules and invariants, `docs/ARCHITECTURE.md` the map, `docs/TECH_NOTES.md` the
  findings; `HANDOFF.md` is transient.

## Open questions

- Which linter should CI use, and should deployment of the Worker move into a pipeline?
- Is the 8 MiB queue cap acceptable for large uploads through the tunnel?
- Does running a Worker as a general TCP relay fit Cloudflare's terms (`docs/TECH_NOTES.md`, S6)?
- Should `HANDOFF.md` be committed or git-ignored? It is not ignored now.
