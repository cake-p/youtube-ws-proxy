# Code Audit Remediation Instructions

## Objective

Address the security, reliability, and maintainability issues identified
in the audit of the `yt-ws-client` project.

Preserve the current architecture and existing behavior wherever
possible. Do not rewrite the project from scratch or introduce unrelated
changes. Make focused, reviewable changes, and document any behavior
that must change for security or correctness.

**Automated tests are required.** Add an automated test suite for the
project, run it as part of the changes, and provide the commands and
results. Do not consider the work complete merely because the source
files pass syntax checks.

## Scope

The audit covered these components:

-   `yt-ws-client.py` --- Python SOCKS5/PAC client.
-   `yt-proxy-worker.js` --- Cloudflare Worker.
-   `gv-cf.user.js` --- browser userscript.

Use the project documentation (`README.md`, `AGENTS.md`, `CLAUDE.md`,
and `HANDOFF.md`) as context. Preserve documented invariants unless a
change is necessary to fix a defect or security issue.

## Remediation status

The implementation is tracked incrementally. Completed findings must stay
marked below, and the corresponding source, tests, and documentation must
remain in the repository.

-   **Completed:** 1.3 Require HTTPS for the Worker endpoint.
-   **Completed:** 2.4 Support TCP half-close correctly.
-   **Remaining:** 1.1 Prevent accidental exposure of an unauthenticated
    SOCKS5 proxy.
-   **Remaining:** 1.2 Reduce exposure of the Cloudflare Worker token.
-   **Remaining:** 2.1 Complete the outbound TCP connection before
    accepting the WebSocket tunnel.
-   **Remaining:** 2.2 Handle XHR network failures explicitly.
-   **Remaining:** 2.3 Fix asynchronous fallback handling in `gvFetch`.
-   Additional improvements in section 3 remain open unless individually
    marked as complete here.

### Recorded verification

The current Python suite is run with:

```bat
python -m unittest discover -s tests -p "test_*.py"
```

Executed verification for the completed findings:

-   `python -m py_compile yt-ws-client.py`
-   `python yt-ws-client.py --help`
-   `python -m unittest discover -s tests -p "test_*.py"`

Current result: 12 tests passed, 0 failed, 0 skipped. This suite covers
Worker URL validation and TCP half-close behavior. It does not replace the
remaining browser, Worker-runtime, and live integration checks.

## 1. High-priority security fixes

### 1.1 Prevent accidental exposure of an unauthenticated SOCKS5 proxy

**File:** `yt-ws-client.py`

The `--listen` option can bind the SOCKS5 server to a non-loopback
interface. The SOCKS5 server does not currently require authentication
and can proxy connections to arbitrary destinations and ports. Binding
it to `0.0.0.0` or another externally reachable interface can therefore
expose an open proxy.

Required changes:

-   Default to a loopback-only bind address.
-   Reject non-loopback bind addresses unless the user explicitly opts
    in through a clearly named, documented option.
-   If external binding is supported, require authentication and apply
    destination/port restrictions. Do not silently expose an
    unauthenticated proxy.
-   Add automated tests covering the default bind address and rejection
    of unsafe external binding.

### 1.2 Reduce exposure of the Cloudflare Worker token

**File:** `gv-cf.user.js`

The userscript exposes its configuration through `window.gvCf`,
including the Worker token. Page JavaScript can read this object. The
token is also sent in query strings for Worker requests. A token
embedded in a userscript running in the page context must not be treated
as a confidential secret.

Required changes:

-   Remove secrets from globally exposed objects and avoid exposing
    internal configuration unnecessarily.
-   Separate permissions and credentials for the HTTP `/gv/` path and
    the TCP `/ws` relay where the deployment model permits it.
-   Restrict browser-facing access to only the routes and operations the
    userscript requires.
-   Do not give the userscript access to diagnostic or administrative
    functionality unless explicitly required.
-   Review whether credentials can be moved to a safer component or
    replaced with short-lived, narrowly scoped credentials.
-   Avoid putting credentials in URLs where possible. If query-string
    authentication must remain for protocol compatibility, document the
    exposure and apply strict scope, expiry, and logging controls.
-   Add tests for route authorization, token validation, and denial of
    unauthorized access.

Do not claim that a token embedded in page-context JavaScript is secret.
If the architecture cannot protect it from page JavaScript, document
that limitation and mitigate it through least privilege and narrow token
scope.

### 1.3 Require HTTPS for the Worker endpoint

**File:** `yt-ws-client.py`

**Status:** COMPLETED. Added explicit HTTPS-only URL validation and
certificate-verification coverage. HTTP, missing schemes, unsupported
schemes, malformed URLs, credentials, paths, query strings, fragments, and
invalid ports are rejected.

**Verification:** `test_worker_url.py`; 9 Worker URL/configuration tests
included in the 12-test Python suite.

The current configuration logic disables TLS for any URL scheme other
than `https`, rather than rejecting unsupported schemes. This can cause
the Worker token to be transmitted over plaintext HTTP.

Required changes:

-   Accept only `https` Worker URLs.
-   Reject `http`, missing schemes, unsupported schemes, and malformed
    URLs with a clear configuration error.
-   Validate that the URL has a hostname.
-   Ensure TLS certificate verification remains enabled.
-   Add automated tests for valid HTTPS URLs and rejected URL forms.

## 2. Reliability and correctness fixes

### 2.1 Complete the outbound TCP connection before accepting the WebSocket tunnel

**File:** `yt-proxy-worker.js`

The Worker currently initiates the outbound TCP connection but does not
wait for `socket.opened` before returning a successful WebSocket
upgrade. The client can therefore believe the tunnel is established even
though the destination connection subsequently fails.

Required changes:

-   Await successful completion of `socket.opened` before returning a
    successful WebSocket upgrade.
-   Add a connection timeout.
-   On connection failure or timeout, close/release resources and return
    an appropriate failure response before upgrading where possible.
-   Ensure the error path does not leave a WebSocket or TCP socket open.
-   Add tests for successful connection, connection rejection, timeout,
    and cleanup.

### 2.2 Handle XHR network failures explicitly

**File:** `gv-cf.user.js`

The XHR tracking logic does not fully handle `error`, `timeout`, and
`abort` events. A fast network failure can be removed from tracking
before the periodic logic records the failed node.

Required changes:

-   Add explicit handlers for XHR `error`, `timeout`, `abort`, and
    completion.
-   Update node health/state consistently for each relevant outcome.
-   Ensure event handlers cannot record the same request outcome
    multiple times.
-   Add tests for fast failures, timeouts, aborts, and successful
    requests.

### 2.3 Fix asynchronous fallback handling in the `fetch` wrapper

**File:** `gv-cf.user.js`

`gvFetch` is asynchronous. A synchronous `try/catch` around its
invocation does not catch a rejection that occurs later through its
returned Promise.

Required changes:

-   Handle asynchronous rejection correctly.
-   Define precisely which failures should trigger fallback to the
    original `fetch`.
-   Do not blindly retry requests: retries can duplicate non-idempotent
    operations or requests whose bodies cannot be replayed.
-   Preserve the original request semantics, including method, headers,
    body, credentials, and relevant options.
-   Add tests for synchronous exceptions, rejected Promises, replayable
    and non-replayable request bodies, and fallback behavior.

### 2.4 Support TCP half-close correctly

**File:** `yt-ws-client.py`

**Status:** COMPLETED. `run_pair` now drains the remaining forwarding
direction for a bounded timeout instead of immediately cancelling it.
TCP EOF is propagated with `write_eof()` where supported.

**Verification:** `test_half_close.py`; 3 half-close tests included in the
12-test Python suite.

The current `run_pair` logic cancels the opposite forwarding task as
soon as either direction completes. This can discard a response when one
side has sent FIN but still expects to receive data.

Required changes:

-   Treat the two forwarding directions independently.
-   Propagate EOF/half-close appropriately instead of immediately
    cancelling the other direction.
-   Allow the remaining direction to drain until it completes or a
    bounded timeout is reached.
-   Ensure cancellation and cleanup still work when the connection is
    fully closed or fails.
-   Add automated tests where the client half-closes its write side and
    continues reading the server response.

## 3. Additional improvements

Address these after the high-priority security and reliability fixes:

-   **WebSocket backpressure:** Add bounded buffering or flow control so
    a slow peer cannot cause unbounded memory growth.
-   **HTTP diagnostics parsing:** Replace regex-based extraction from
    raw HTTP responses with proper handling of status lines, headers,
    content length, and chunked transfer encoding as applicable.
-   **Node-state cleanup:** Remove stale entries from `NODES` in both
    `yt-ws-client.py` and `gv-cf.user.js`, using a documented expiry or
    pruning policy.
-   **WebSocket framing:** Review handling of fragmented WebSocket
    messages and ensure the implementation follows the protocol
    requirements relevant to this client.
-   **SOCKS5 method negotiation:** Validate the authentication methods
    offered by the client and reject unsupported or unacceptable methods
    explicitly.
-   **Worker token comparison:** Review token comparison and
    authentication handling. Use an appropriate constant-time comparison
    where applicable, while recognizing that this alone does not solve
    token exposure in the browser.
-   **Resource lifecycle:** Verify that sockets, streams, timers,
    listeners, and tasks are released on every success, failure,
    timeout, and cancellation path.

## 4. Automated tests --- mandatory

**An automated test suite is a required deliverable, not an optional
recommendation.**

Create tests that can be run repeatedly in a clean development
environment. Use the existing project toolchain where practical; if no
test framework exists, introduce a lightweight, documented one.

At minimum, cover the following areas:

### Python client tests

-   Worker URL validation: HTTPS accepted; HTTP and malformed URLs
    rejected.
-   SOCKS5 bind defaults and unsafe external-bind protection.
-   SOCKS5 method negotiation and unsupported methods.
-   TCP forwarding in both directions.
-   TCP half-close behavior.
-   Connection errors, cancellation, and timeout cleanup.
-   HTTP diagnostics parsing, including chunked responses if supported.
-   Stale node-state cleanup.

### Cloudflare Worker tests

-   Authentication success and failure.
-   Authorization boundaries between `/gv/`, `/ws`, and `/diag`.
-   Hostname allowlist enforcement, including rejected hostnames and
    ports.
-   Outbound TCP connection success, failure, and timeout.
-   WebSocket close/error handling and resource cleanup.
-   Bounded buffering/backpressure behavior.

Mock Cloudflare-specific APIs where necessary, but keep tests
representative of the Worker runtime contract.

### Userscript tests

-   Token/configuration exposure boundaries.
-   XHR success, network error, timeout, and abort handling.
-   `fetch` success and asynchronous rejection.
-   Fallback behavior for replayable and non-replayable requests.
-   Prevention of duplicate retries or duplicate outcome recording.
-   Node-state expiry and cleanup.

Use a browser-like test environment or focused mocks for DOM, XHR, and
`fetch` APIs. Clearly document any behavior that cannot be reliably
tested without a real browser.

### Test quality requirements

-   Tests must assert observable behavior, not merely that functions
    execute without throwing.
-   Include regression tests for every defect fixed in this audit.
-   Include negative tests for security boundaries and invalid inputs.
-   Keep tests deterministic; avoid dependence on public services or
    live Worker deployments.
-   Do not use real production tokens or credentials in tests.
-   Provide fixtures and mocks for external network dependencies.
-   Make the test suite runnable through one documented command, such as
    `pytest` and the project's JavaScript test command.
-   Add a CI workflow if the repository already uses CI or if it can be
    introduced without unnecessary infrastructure.

### Required completion report

When implementation is complete, report:

1.  Which audit findings were fixed.
2.  Which files changed.
3.  Which automated tests were added.
4.  The exact commands used to run the tests.
5.  The test results, including passed, failed, and skipped counts.
6.  Any remaining limitations or findings that could not be fixed.
7.  Any manual integration checks still required.

Do not report tests as passing unless they were actually executed.
Syntax checks alone do not satisfy the automated-testing requirement.

## 5. Implementation constraints

-   Preserve the existing architecture and documented behavior wherever
    possible.
-   Prefer small, isolated changes over broad refactoring.
-   Do not weaken TLS verification, authentication, destination
    restrictions, or error handling to make tests pass.
-   Do not log tokens, authorization headers, or other credentials.
-   Do not introduce silent fallback behavior that can change request
    semantics.
-   Keep configuration errors explicit and actionable.
-   Update `README.md` and relevant documentation when configuration,
    security behavior, or test commands change.
-   Do not remove existing functionality without explaining why and
    documenting the replacement.

## 6. Definition of done

The work is complete only when all of the following are true:

-   All P1 security findings are fixed or have a clearly documented,
    explicitly accepted mitigation.
-   The WebSocket connection lifecycle and TCP half-close behavior are
    corrected.
-   XHR and `fetch` error/fallback handling are covered by regression
    tests.
-   Automated tests exist for Python, Worker, and userscript behavior,
    with any environment limitations clearly identified.
-   The complete automated test suite has been executed and its results
    reported.
-   Syntax/lint checks pass where configured.
-   Documentation reflects the updated behavior and includes test
    instructions.
-   No credentials or production secrets are included in the repository
    or test fixtures.

**Do not mark the task complete without an automated test suite and
recorded test results.**
