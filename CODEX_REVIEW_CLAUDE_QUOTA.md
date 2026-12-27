## Verdict — Request changes

The feature is reasonably structured, with inherited authentication and CSRF protection. I found several correctness and privacy issues worth fixing before merging.

| Severity | Location | Finding |
|---|---|---|
| **Medium** | `app.py:1225–1227, 1558–1563` | Failed CLI calls expose up to 300 characters of stderr/stdout through the API. Regex redaction cannot guarantee privacy. Return a fixed error message and exit code. |
| **Medium** | `app.py:431–449` | Year inference accepts resets up to 24 hours in the past and can interpret older dates as almost a year ahead. Validate reset times against the expected five-hour or seven-day window. Explicit years also bypass freshness checks. |
| **Medium** | `app.py:451–462`, `static/index.html:731–735` | The first parsed window determines the headline percentage, and status is always `allowed`. An exhausted weekly quota can coexist with a reassuring session percentage. Display both windows or identify the limiting one. |
| **Medium** | `app.py:1221–1231`, `static/index.html:731–735, 910` | Failed refreshes preserve previous values without marking them stale. Expired resets also continue displaying cached percentages. Show freshness and mark expired data unknown. |
| **Low** | `app.py:413–429` | Parsing requires a very specific English, single-line format. Invalid hours such as `13pm` are silently normalized, percentages above 100 are clamped, and malformed month names can match their first three letters. |
| **Low** | `app.py:1209–1219` | The 30-second timeout bounds the direct subprocess, but descendants may survive. Both output streams are buffered without limits before the parser's 64 KiB check. Concurrent refresh requests can also launch multiple processes. |

## Checks passed

- **Authentication and CSRF** — `app.py:1530–1542, 1556` inherits local-request validation, authentication, required custom header and cookie-origin enforcement.
- **Subprocess invocation** — `app.py:1209–1219` uses fixed arguments, no shell, closed stdin, a timeout and an environment excluding the console token.
- **Successful parsing privacy** — `app.py:444–462` constructs allowlisted fields without retaining raw CLI output.
- **Timezone handling** — `app.py:426–449` uses the reported `ZoneInfo` timezone and preserves the instant when converting to server-local ISO format. December-to-January rollover works in ordinary cases.
- **UI rendering** — `static/index.html:729–735, 771–774, 895–910` uses safe text rendering, disables Refresh during requests, sends the CSRF header and handles disconnected or missing percentages as unknown.

## Test gaps

`tests/test_pixel_office.py:149–161` covers a successful two-window parse and basic privacy. It does not assert reset timestamps.

Add coverage for year rollover, timezone conversion, malformed and partial output, exhausted weekly limits, timeout and failure privacy, stale-state preservation, and endpoint-specific authentication/CSRF checks.

**Scope:** Static review only. No files modified, tests executed, or live Claude CLI calls made. Actual `/usage` output compatibility remains unverified.