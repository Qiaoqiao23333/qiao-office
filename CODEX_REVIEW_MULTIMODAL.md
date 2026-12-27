## Verdict — Request changes

Two high-severity security issues should block release. The core attachment implementation is otherwise sound, with several UI and agent-access gaps.

| Severity | Finding | Location |
|---|---|---|
| **High** | **Download path escape.** Only the final file is checked for symlinks. An agent can replace the `attachments` directory with a symlink, exposing same-named files outside the workspace. The separate check and read also introduce a race. Use directory-relative, no-follow opens and verify the opened file. | `app.py:1618–1623` |
| **High** | **HTTP response header injection.** User-controlled MIME values reach `send_header` without rejecting CR/LF. An authenticated upload can inject response headers or potentially serve active HTML under the application origin. Use a fixed `application/octet-stream` download type or strictly validate MIME values. | `app.py:579,1625–1628` |
| **Medium** | Downloads read the entire file without a size bound. Agents can replace an uploaded file with a much larger file, bypassing upload limits and exhausting server memory. | `app.py:1623` |
| **Medium** | Claude receives instructions prohibiting file access. Only eligible UTF-8 files up to 16 KiB enter its inline context. Image, audio and larger attachment tasks can silently become unusable. Warn users before submission or route to a capable agent. | `app.py:505–525,905–919` |
| **Medium** | Recording and submission can overlap. Late recorder or transcription callbacks can populate the next task. Files added during submission can also be cleared without being sent. Lock the form during submission and isolate recording sessions. | `static/index.html:930,937–950` |
| **Medium** | Microphone tracks can remain active if recorder initialization or startup fails. Recording has no duration or size cutoff. Speech recognition starts automatically where available and may use a remote service without explicit disclosure. | `static/index.html:938–944` |
| **Medium** | Client validation omits aggregate size and empty-file checks. Rejected voice recordings still display “Voice recorded and attached.” | `static/index.html:928,940` |
| **Low** | Document-wide paste captures files even outside the task form, creating accidental attachment risk. | `static/index.html:935` |
| **Low** | Attachment names and MIME values are interpolated directly into the agent prompt. Embedded newlines can confuse manifest boundaries. Serialize metadata as clearly delimited untrusted data. | `app.py:916–920` |

### Checks passed

- **Upload limits** — Strict base64 decoding, five files, 5 MiB each, 10 MiB aggregate, and 16 MiB request cap. `app.py:40–43,570–595,1565–1575`
- **Filename handling** — Sanitization, duplicate-name handling and upload-directory symlink checks. `app.py:636–650`
- **Authentication and CSRF** — Download requires authentication and local-request checks. POST retains custom-header and origin protections. `app.py:1578–1581,1607–1611,1643–1649`
- **DOM XSS and polling** — Attachment labels use text nodes. Regular polling does not reset pending attachments. `static/index.html:466–467,749–750,908–915,926–927`

### Test coverage

**Insufficient.** `tests/test_pixel_office.py:163–176` covers successful attachment creation only. Existing inventory and HTTP security tests provide partial coverage.

Add regression tests for symlinked parent directories, MIME header injection, authenticated and unauthorized downloads, malformed base64, exact and exceeded limits, duplicate/traversal filenames, agent-specific manifests, and recording/submission races.

*Static review only. No files modified, tests executed, or files outside the three requested files inspected.*