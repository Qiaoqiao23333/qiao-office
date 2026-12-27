## Overall verdict

**FAIL — blocking issues remain.** The HTTP security foundation is reasonable, but task isolation, credential protection, and quota-only failover do not meet the stated requirements.

## Findings

| Severity | Location | Finding and concrete fix |
|---|---|---|
| **Critical** | `start.sh:18–19`, `app.py:877–886,966–975,1357–1372` | The session token is inherited by CLI subprocesses through the environment and printed into `server.log`, whose permissions depend on the caller's umask. Generate the token inside the server, remove it from child environments, suppress token logging, and set `umask 077`. |
| **High** | `app.py:123–130,400–414,644–675,703–704` | Workspace isolation relies on working directories, prompt instructions, and final-component symlink checks. These do not enforce filesystem confinement. Check every path component against the trusted task root, enforce OS-level confinement while preserving CLI defaults, and avoid executing Git against untrusted repository configuration. |
| **High** | `app.py:49–58,236–249,721–749,931–949,989–999` | Failover scans combined result and error text. Bare `429`, incidental discussion of rate limits, or Claude's ordinary `rate_limit_event` metadata can trigger an unintended switch after an unrelated failure. Classify trusted, structured terminal errors exclusively and reject ambiguous matches. |
| **High** | `app.py:559–581,695–703,748–769` | Concurrent continuation requests can launch multiple workers against one workspace. The switch-count check and increment are also separate transactions, allowing the one-switch limit to be exceeded. Atomically claim execution and conditionally transition the relay under the state lock. |
| **High** | `app.py:1193–1202,1261–1264,1284–1294` | Requests without Origin and Referer pass origin validation. Additionally, the session cookie is shared across ports on `127.0.0.1`. Require exact Origin for cookie-authenticated mutations, reject conflicting Fetch Metadata, and use an origin-scoped credential for API authentication. |
| **Medium** | `app.py:264–268,310–315,932–936,1079–1081,1309–1313` | Quota parsers whitelist keys but stringify unexpected nested values. Raw Claude output and upstream error messages can also expose unapproved metadata. Validate scalar types and allowed values, and persist or return sanitized errors only. |
| **Medium** | `stop.sh:15–34`, `app.py:885,974,1374–1379` | Shutdown signals only the server. Independently sessioned CLI processes can survive and leave tasks marked running. Implement graceful shutdown that terminates tracked process groups, waits for them, and reconciles task state. Verify process identity more strictly than `*app.py*`. |
| **Medium** | `app.py:1121–1124`, `static/index.html:991–995`, `muse_bridge.py:81–105` | Direct Muse connectivity is correctly marked disconnected, but SSH verification is hardcoded true, and local bridge operations claim SSH provenance without checking it. Report SSH status as unknown until independently verified. |
| **Low** | `app.py:612–615,752–769` | The checkpoint records the backup as the previous agent because relay state changes first. Capture the original agent before transitioning and publish the relay only after checkpoint creation succeeds. |

## Acceptance gaps

Existing tests in `tests/test_pixel_office.py` cover useful baseline behavior but omit:

- **Authentication and CSRF** — cookie bootstrap, missing Origin, conflicting Referer, cross-port credentials, and unauthenticated mutations with valid CSRF headers.
- **Workspace isolation** — ancestor symlinks, concurrent continuation, hostile Git configuration, and subprocess environment leakage.
- **CLI execution** — actual argv assertions, default approval preservation, and absence of bypass flags.
- **Failover** — incidental `429` text, normal quota telemetry accompanying unrelated failures, concurrent relay attempts, and checkpoint failure.
- **Quota privacy** — nested unexpected values and raw error leakage.
- **Lifecycle and bridge** — orphaned subprocesses, stale PID handling, and truthful connectivity reporting.

## What I verified

- Loopback-only binding and exact Host validation (`app.py:1190–1191,1340–1345`).
- Authentication checks, explicit foreign-origin rejection, and mandatory POST CSRF header (`app.py:1193–1233,1284–1291`).
- Claude and Codex use argv arrays with no explicit sandbox or approval bypass flags (`app.py:867–886,959–975`).
- Unique task workspace creation and basic symlink filtering.
- Explicit quota-field selection and sequential single-switch logic.
- Direct Muse bridge disconnection in both backend and frontend.
- All six requested files were reviewed.

**Verification scope:** Static, read-only review. I did not execute the test suite because it creates temporary files outside the project directory. No files were modified, and no files outside the project were inspected.